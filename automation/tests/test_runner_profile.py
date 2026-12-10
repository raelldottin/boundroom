"""Claude runner profiles, the ceiling, the slice allowlist and no nested runs (SPEC-008 PS-11 to PS-21)."""

from __future__ import annotations

import fcntl
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Callable, Optional

import automation.tests.fake_ps  # noqa: F401  (the ps double on PATH, as conftest.py does under pytest)
from automation.supervisor import runner_profile as rp

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_AGENT = REPO_ROOT / "automation/supervisor/run_agent.sh"
SLICE = {
    "slice_id": "S-1",
    "allowed_paths": ["src/**", "docs/guide.md"],
    "required_validations": ["make test"],
}
POLICY = {"supervisor_owned_paths": ["automation/queue/**", "AGENTS.md"]}


def choose(requested: str, parent: Optional[str] = None, **environ: str) -> rp.RunnerProfile:
    return rp.choose({"runner_profile": requested}, environ, parent)


Process = tuple[str, str, str]  # (ppid, comm, args)


def stub_ps(table: dict[str, Process]) -> Callable[[str, str], str]:
    """A stand-in for ``ps -o <field>= -p <pid>``: an unknown pid answers nothing, as ``ps`` does."""
    fields = ("ppid", "comm", "args")
    return lambda field, pid: table[pid][fields.index(field)] if pid in table else ""


def chain(*processes: tuple[str, str]) -> dict[str, Process]:
    """A process table of ``(comm, args)``, nearest first from pid 200; the last one's parent is pid 0."""
    return {
        str(200 + depth): (str(201 + depth) if depth + 1 < len(processes) else "0", comm, args)
        for depth, (comm, args) in enumerate(processes)
    }


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="runner-profile-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def tree(self, *processes: tuple[str, str]) -> str:
        """A fake process tree for the ``ps`` double, nearest first; returns the first pid."""
        lines = []
        for depth, (comm, args) in enumerate(processes):
            parent = depth + 201 if depth + 1 < len(processes) else 0
            lines.append(f"{depth + 200}\t{parent}\t{comm}\t{args}")
        path = self.tmp / "tree.tsv"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.environ["FAKE_PS_TREE"] = str(path)
        return "200"


class ParentResolutionTests(TempCase):
    def setUp(self) -> None:
        super().setUp()
        previous = os.environ.get("FAKE_PS_TREE")
        self.addCleanup(
            lambda: (
                os.environ.__setitem__("FAKE_PS_TREE", previous) if previous is not None else os.environ.pop("FAKE_PS_TREE", None)
            )
        )

    def test_ps16_only_the_two_permission_flags_are_read(self) -> None:
        cases = {
            "claude --permission-mode bypassPermissions --settings x.json": "bypassPermissions",
            "claude --permission-mode=acceptEdits": "acceptEdits",
            "claude --dangerously-skip-permissions --permission-mode default": "bypassPermissions",
            "claude --print --model opus": "default",
            "claude --permission-prompt-tool=stdio --permission-mode plan": "plan",
        }
        for args, expected in cases.items():
            with self.subTest(args=args):
                self.assertEqual(expected, rp.launch_mode(args))

    def test_a_permission_mode_flag_without_a_value_leaves_the_default(self) -> None:
        self.assertEqual("default", rp.launch_mode("claude --permission-mode"))

    def walk(self, table: dict[str, Process], start: int = 200) -> Optional[str]:
        return rp.parent_launch_mode(start, ps=stub_ps(table))

    def test_ps16_the_nearest_claude_ancestor_decides(self) -> None:
        table = chain(
            ("python3", "python3 run_next.py"),
            ("/opt/claude/versions/2.1.3", "claude --permission-mode acceptEdits"),
            ("claude", "claude --permission-mode plan"),
        )
        self.assertEqual("acceptEdits", self.walk(table))

    def test_claude_is_known_by_its_command_name_its_program_or_its_script(self) -> None:
        self.assertEqual("plan", self.walk(chain(("/usr/local/bin/claude", "x --permission-mode plan"))))
        self.assertEqual("plan", self.walk(chain(("2.1.3", "/usr/local/bin/claude --permission-mode plan"))))
        self.assertEqual("acceptEdits", self.walk(chain(("node", "node /x/claude --permission-mode acceptEdits"))))
        self.assertEqual("default", self.walk(chain(("node", "node /x/claude"))))

    def test_ps17_no_claude_ancestor_or_a_nearer_harness_means_unknown(self) -> None:
        self.assertIsNone(self.walk(chain(("-zsh", "-zsh"), ("/usr/bin/login", "/usr/bin/login -fpl someone"))))
        nearer_hermes = chain(
            ("python3.12", "python3.12 /opt/hermes/bin/hermes chat"),
            ("/opt/claude/versions/2.1.3", "claude --dangerously-skip-permissions"),
        )
        self.assertIsNone(self.walk(nearer_hermes))

    def test_only_an_interpreter_names_its_script_as_the_harness(self) -> None:
        # A shell running a file called claude is not Claude Code, and an interpreter with no script names nothing.
        self.assertIsNone(self.walk(chain(("sh", "sh claude"), ("launchd", "/sbin/launchd"))))
        self.assertIsNone(self.walk(chain(("node", "node"))))

    def test_the_walk_stops_at_pid_0_or_an_empty_parent(self) -> None:
        bypass = ("1", "claude", "claude --dangerously-skip-permissions")
        for root_parent in ("0", ""):
            with self.subTest(root_parent=root_parent):
                table = {"200": (root_parent, "python3", "python3 run_next.py"), root_parent: bypass}
                self.assertIsNone(self.walk(table))

    def test_the_walk_reads_at_most_64_ancestors(self) -> None:
        claude = ("claude", "claude --permission-mode acceptEdits")
        self.assertEqual("acceptEdits", self.walk(chain(*[("sh", "sh")] * 63, claude)))
        self.assertIsNone(self.walk(chain(*[("sh", "sh")] * 64, claude)))

    def test_a_cycle_in_the_process_table_ends_the_walk(self) -> None:
        table = {"200": ("201", "sh", "sh"), "201": ("200", "sh", "sh")}
        self.assertIsNone(self.walk(table))

    def test_a_ps_that_knows_no_process_means_no_parent(self) -> None:
        # The real ps double, which exits 1 without a tree: that is an empty answer, not an error.
        os.environ.pop("FAKE_PS_TREE", None)
        self.assertIsNone(rp.parent_launch_mode(200))

    def test_the_real_ps_is_read_through_its_fields(self) -> None:
        start = self.tree(
            ("python3", "python3 run_next.py"), ("/opt/claude/versions/2.1.3", "claude --permission-mode acceptEdits")
        )
        self.assertEqual("acceptEdits", rp.parent_launch_mode(int(start)))

    def test_the_process_tree_is_read_only_for_the_parent_profile(self) -> None:
        # The ps double answers an unknown pid, such as this process's parent, with the tree's first line.
        self.tree(("claude", "claude --permission-mode acceptEdits"))
        record = rp.choose({"runner_profile": "parent"}, {}).record()
        self.assertEqual(("acceptEdits", "edits"), (record["parent_mode"], record["effective"]))
        # Any other profile never starts ps, the out-of-process dependency, so it costs no subprocess.
        no_ps = AssertionError("ps was started for a profile that is not parent")
        for flags in ({}, {"runner_profile": "edits"}, {"runner_profile": "bounded"}):
            with self.subTest(flags=flags), unittest.mock.patch.object(rp.subprocess, "run", side_effect=no_ps):
                self.assertIsNone(rp.choose(flags, {}).record()["parent_mode"])


class ChoiceTests(unittest.TestCase):
    def test_ps16_each_parent_mode_maps_to_its_row(self) -> None:
        rows = {
            "bypassPermissions": ("unbounded", "edits"),
            "acceptEdits": ("edits", "edits"),
            "default": ("bounded", "bounded"),
            "dontAsk": ("bounded", "bounded"),
            "auto": ("edits", "edits"),
        }
        for parent, (resolved, effective) in rows.items():
            with self.subTest(parent=parent):
                profile = choose("parent", parent)
                self.assertEqual((resolved, effective), (profile.resolved, profile.effective))
                self.assertEqual(rp.MODES[effective], profile.mode)

    def test_ps19_a_plan_mode_parent_starts_nothing(self) -> None:
        with self.assertRaises(rp.ProfileRefused):
            choose("parent", "plan")

    def test_ps17_an_unknown_parent_falls_back_to_bounded_with_the_sandbox(self) -> None:
        profile = choose("parent", None)
        self.assertEqual(("bounded", True), (profile.effective, profile.sandbox))
        self.assertIn("fallback", " ".join(profile.reasons))

    def test_a_mode_this_code_does_not_know_also_gets_the_sandbox(self) -> None:
        profile = choose("parent", "someFutureMode")
        self.assertEqual(("bounded", True), (profile.effective, profile.sandbox))

    def test_claude_code_21_manual_mode_resolves_like_default(self) -> None:
        # The RA-SET-009 canary: a Manual parent reported "manual", which fell through to the fallback.
        for mode in ("manual", "default"):
            profile = choose("parent", mode)
            self.assertEqual(("bounded", "dontAsk", False), (profile.effective, profile.mode, profile.sandbox))
            self.assertIn(f"the parent runs {mode}", " ".join(profile.reasons))

    def test_ps18_the_effective_profile_is_the_lower_of_request_and_ceiling(self) -> None:
        for requested, ceiling in itertools.product(("bounded", "edits", "unbounded"), rp.CEILINGS):
            with self.subTest(requested=requested, ceiling=ceiling):
                profile = choose(requested, BOUNDROOM_CLAUDE_PROFILE_CEILING=ceiling)
                expected = min(requested, ceiling, key=lambda name: rp._RANK[name])
                self.assertEqual(expected, profile.effective)

    def test_ps13_unbounded_needs_the_isolation_declaration_or_an_explicit_ceiling(self) -> None:
        with self.assertRaises(rp.ProfileRefused) as caught:
            choose("unbounded")
        self.assertIn("BOUNDROOM_CLAUDE_ISOLATED", str(caught.exception))
        self.assertEqual("unbounded", choose("unbounded", BOUNDROOM_CLAUDE_ISOLATED="1").effective)
        self.assertEqual("unbounded", choose("unbounded", BOUNDROOM_CLAUDE_PROFILE_CEILING="unbounded").effective)

    def test_a_bypass_parent_is_lowered_to_edits_unless_isolated(self) -> None:
        self.assertEqual("parent → unbounded → edits (ceiling)", choose("parent", "bypassPermissions").chain())
        self.assertEqual("unbounded", choose("parent", "bypassPermissions", BOUNDROOM_CLAUDE_ISOLATED="1").effective)

    def test_custom_needs_its_file_and_is_not_capped(self) -> None:
        with self.assertRaises(rp.ProfileRefused):
            choose("custom")
        profile = choose("custom", BOUNDROOM_CLAUDE_SETTINGS="/etc/mine.json", BOUNDROOM_CLAUDE_PROFILE_CEILING="bounded")
        self.assertEqual(("custom", None), (profile.effective, profile.mode))

    def test_unknown_values_are_refused(self) -> None:
        with self.assertRaises(rp.ProfileRefused):
            rp.choose({}, {"BOUNDROOM_CLAUDE_PROFILE": "yolo"}, None)
        with self.assertRaises(rp.ProfileRefused):
            choose("edits", BOUNDROOM_CLAUDE_PROFILE_CEILING="everything")

    def test_bounded_is_the_default_and_only_the_mode_override_alone_turns_profiles_off(self) -> None:
        """SPEC-008 decision 1 (2026-11-12): bounded from v0.4.0 (RA-SET-010)."""
        self.assertTrue(rp.configured({}, {}))
        default = rp.choose({}, {}, None)
        self.assertEqual(
            ("bounded", "default", "dontAsk", True), (default.requested, default.requested_source, default.mode, default.sandbox)
        )
        self.assertFalse(rp.configured({}, {"BOUNDROOM_CLAUDE_PERMISSION_MODE": "acceptEdits"}))
        both = {"BOUNDROOM_CLAUDE_PERMISSION_MODE": "acceptEdits", "BOUNDROOM_CLAUDE_PROFILE": "edits"}
        self.assertTrue(rp.configured({}, both))
        self.assertTrue(rp.configured({"runner_profile": "edits"}, {"BOUNDROOM_CLAUDE_PERMISSION_MODE": "acceptEdits"}))
        # v0.7.0 stopped reading the pre-0.3.0 name: it no longer turns the profile off (a run refuses it first).
        self.assertTrue(rp.configured({}, {"REPO_AUTOMATION_CLAUDE_PERMISSION_MODE": "bypassPermissions"}))

    def test_the_ceiling_flag_wins_over_its_variable(self) -> None:
        profile = rp.choose(
            {"runner_profile": "edits", "runner_profile_ceiling": "bounded"}, {"BOUNDROOM_CLAUDE_PROFILE_CEILING": "edits"}, None
        )
        self.assertEqual(("bounded", "flag --runner-profile-ceiling"), (profile.effective, profile.ceiling_source))

    def test_the_way_back_to_bypass_is_unbounded_and_isolated(self) -> None:
        profile = rp.choose({}, {"BOUNDROOM_CLAUDE_PROFILE": "unbounded", "BOUNDROOM_CLAUDE_ISOLATED": "1"}, None)
        self.assertEqual("bypassPermissions", profile.mode)

    def test_a_parent_profile_gives_one_reason_for_its_resolution(self) -> None:
        self.assertEqual(
            ("no Claude Code parent, or its flags couldn't be read: the fallback profile, bounded",),
            choose("parent", None).reasons,
        )
        self.assertEqual(
            ("the parent runs default: headless, so every action is pre-approved or denied",), choose("parent", "default").reasons
        )

    def test_a_lowering_ceiling_says_so_and_a_profile_under_it_gives_no_reason(self) -> None:
        self.assertEqual(
            ("the ceiling (bounded, env BOUNDROOM_CLAUDE_PROFILE_CEILING) lowered edits to bounded",),
            choose("edits", BOUNDROOM_CLAUDE_PROFILE_CEILING="bounded").reasons,
        )
        self.assertEqual((), choose("bounded").reasons)

    def test_a_chosen_profile_cannot_be_changed_afterwards(self) -> None:
        profile = choose("bounded")
        with self.assertRaises(AttributeError):  # dataclasses.FrozenInstanceError
            setattr(profile, "effective", "unbounded")  # what a careless caller would do; ty refuses the plain form

    def test_ps21_the_record_names_every_step(self) -> None:
        self.assertEqual(
            {
                "requested": "parent",
                "requested_source": "flag --runner-profile",
                "parent_mode": "bypassPermissions",
                "resolved": "unbounded",
                "ceiling": "edits",
                "ceiling_source": "default",
                "effective": "edits",
                "permission_mode": "acceptEdits",
                "sandbox": False,
                "reasons": ["the parent runs bypassPermissions", "the ceiling (edits, default) lowered unbounded to edits"],
            },
            choose("parent", "bypassPermissions").record(),
        )


class SliceSettingsTests(TempCase):
    def test_ps11_the_allowlist_is_a_pure_function_of_the_slice_and_policy(self) -> None:
        profile = choose("edits")
        first = rp.slice_settings(SLICE, POLICY, profile)
        self.assertEqual(first, rp.slice_settings(json.loads(json.dumps(SLICE)), dict(POLICY), profile))
        allow = first["permissions"]["allow"]
        self.assertIn("Edit(src/**)", allow)
        self.assertIn("Edit(docs/guide.md)", allow)
        self.assertIn("Bash(make test)", allow)
        self.assertIn("Bash(git push)", allow)
        self.assertEqual("acceptEdits", first["permissions"]["defaultMode"])

    def test_ps12_owned_paths_git_claude_and_secrets_are_denied(self) -> None:
        deny = rp.slice_settings({**SLICE, "allowed_paths": ["**"]}, POLICY, choose("edits"))["permissions"]["deny"]
        for rule in (
            "Edit(AGENTS.md)",
            "Edit(automation/queue/**)",
            "Edit(.git/**)",
            "Edit(.claude/**)",
            "Read(~/.ssh/**)",
            "WebFetch",
        ):
            self.assertIn(rule, deny)

    # Every profile whose per-slice settings file the supervisor writes. "parent" with no parent falls back to bounded.
    ATTRIBUTION_PROFILES = [
        choose("bounded"),
        choose("edits"),
        choose("unbounded", BOUNDROOM_CLAUDE_ISOLATED="1"),
        choose("parent"),
    ]

    def test_by_default_the_runner_keeps_claude_codes_own_attribution(self) -> None:
        """Absent or true, ``policy.runner_attribution`` leaves attribution to Claude Code and the project.

        The settings file then says nothing about it, so Claude Code's default, trailers included, or the
        project's own Claude Code settings decide, and the profile's permissions and sandbox are unchanged.
        """
        for policy in (POLICY, {**POLICY, "runner_attribution": True}):
            for profile in self.ATTRIBUTION_PROFILES:
                for lane in (False, True):
                    with self.subTest(policy=policy, mode=profile.effective, lane=lane):
                        self.assertNotIn("attribution", rp.slice_settings(SLICE, policy, profile, lane=lane))
            with rp.runner_environment(SLICE, policy, choose("bounded"), {}) as env:
                written = json.loads(Path(env[rp.RUNNER_SETTINGS_ENV]).read_text(encoding="utf-8"))
            self.assertNotIn("attribution", written)

    def test_a_queue_that_turns_runner_attribution_off_adds_none_to_its_commits(self) -> None:
        """RA-LANE-011's canary: a lane runner's commit carried Claude Code's Co-Authored-By trailer.

        A repository that refuses agent trailers, as Boundroom does, sets ``"runner_attribution": false``.
        The empty strings and the false, not ``attribution: false``, because versions before 2.1.281 skip a
        settings file holding that. Only attribution changes.
        """
        expected = {"commit": "", "pr": "", "sessionUrl": False}
        off = {**POLICY, "runner_attribution": False}
        for profile in self.ATTRIBUTION_PROFILES:
            for lane in (False, True):
                with self.subTest(mode=profile.effective, lane=lane):
                    settings = rp.slice_settings(SLICE, off, profile, lane=lane)
                    self.assertEqual(expected, settings.pop("attribution"))
                    self.assertEqual(rp.slice_settings(SLICE, POLICY, profile, lane=lane), settings)
        with rp.runner_environment(SLICE, off, choose("bounded"), {}) as env:
            written = json.loads(Path(env[rp.RUNNER_SETTINGS_ENV]).read_text(encoding="utf-8"))
        self.assertEqual(expected, written["attribution"])

    def test_the_custom_profile_keeps_the_operators_file_whatever_runner_attribution_says(self) -> None:
        operator_file = self.tmp_file('{"attribution": {"commit": "Co-Authored-By: someone"}}')
        environ = {rp.CUSTOM_SETTINGS_ENV: str(operator_file)}
        for value in (False, True):
            with self.subTest(runner_attribution=value):
                profile = rp.choose({"runner_profile": "custom"}, environ, None)
                with rp.runner_environment(SLICE, {**POLICY, "runner_attribution": value}, profile, environ) as env:
                    self.assertEqual(str(operator_file), env[rp.RUNNER_SETTINGS_ENV])
                self.assertEqual(
                    {"commit": "Co-Authored-By: someone"},
                    json.loads(operator_file.read_text(encoding="utf-8"))["attribution"],
                )

    def tmp_file(self, text: str) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="runner-profile-custom-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        path = directory / "settings.json"
        path.write_text(text, encoding="utf-8")
        return path

    def test_only_edit_rules_name_files_because_claude_code_ignores_write_rules(self) -> None:
        # The RA-SET-009 canary: Claude Code warned that Write(path) rules are not matched by file
        # permission checks, and that Edit rules cover every file-editing tool.
        permissions = rp.slice_settings(SLICE, POLICY, choose("bounded"))["permissions"]
        self.assertFalse([rule for rule in permissions["allow"] + permissions["deny"] if rule.startswith("Write(")])

    def test_the_runner_may_write_its_handoff_and_nothing_else_outside_its_paths(self) -> None:
        # The RA-SET-009 canary: a bounded runner couldn't write its handoff, so no slice could pass.
        handoff = "automation/handoffs/20261112T000000Z-S-1.json"
        allow = rp.slice_settings(SLICE, POLICY, choose("bounded"), handoff)["permissions"]["allow"]
        self.assertIn(f"Edit({handoff})", allow)
        self.assertNotIn("Edit(automation/handoffs/**)", allow)
        self.assertNotIn(f"Edit({handoff})", rp.slice_settings(SLICE, POLICY, choose("bounded"))["permissions"]["allow"])
        with rp.runner_environment(SLICE, POLICY, choose("bounded"), {}, handoff=handoff) as env:
            written = json.loads(Path(env[rp.RUNNER_SETTINGS_ENV]).read_text(encoding="utf-8"))
        self.assertIn(f"Edit({handoff})", written["permissions"]["allow"])

    def test_proof_instructions_grant_no_shell_permission(self) -> None:
        item = dict(SLICE, required_validations=["proof: inspect", "  PROOF: *", "make proof:check"])
        settings = rp.slice_settings(item, POLICY, choose("bounded"))
        notes = rp.runner_notes(settings)
        self.assertIn("Bash(make proof:check)", notes)
        self.assertNotIn("proof: inspect", notes)
        self.assertNotIn("PROOF: *", notes)

    def test_large_history_keeps_every_previous_handoff_denied(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / "automation/handoffs"
            directory.mkdir(parents=True)
            paths = [f"automation/handoffs/S-{i:04}.json" for i in range(803)]
            for path in paths:
                (root / path).touch()
            settings = rp.slice_settings(
                SLICE,
                {"supervisor_owned_paths": ["automation/handoffs/"]},
                choose("bounded"),
                "automation/handoffs/current.json",
                root,
            )
            rules = [r for r in settings["permissions"]["deny"] if r.startswith("Edit(automation/handoffs/")]
            self.assertEqual(rules, [f"Edit({path})" for path in paths])

    def test_an_owned_handoff_directory_still_lets_the_runner_write_its_handoff(self) -> None:
        # v0.5.0: the example queue owns automation/handoffs/, and deny beats allow in Claude Code,
        # so a deny for that directory blocked every bounded runner's handoff.
        example = json.loads(Path("automation/examples/example-slices.json").read_text(encoding="utf-8"))
        policy = example["policy"]
        self.assertIn("automation/handoffs/", policy["supervisor_owned_paths"])
        handoff = "automation/handoffs/20261119T000000Z-S-1.json"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "automation/handoffs").mkdir(parents=True)
            (root / "automation/handoffs/earlier.json").write_text("{}", encoding="utf-8")
            (root / handoff).write_text("{}", encoding="utf-8")
            permissions = rp.slice_settings(SLICE, policy, choose("bounded"), handoff, root)["permissions"]
        self.assertIn(f"Edit({handoff})", permissions["allow"])
        covering = [
            rule for rule in permissions["deny"] if rule.startswith("Edit(") and handoff.startswith(rule[5:-1].rstrip("*/"))
        ]
        self.assertEqual([], covering, "no deny rule may cover the handoff")
        self.assertIn("Edit(automation/handoffs/earlier.json)", permissions["deny"])
        for entry in policy["supervisor_owned_paths"]:
            if entry != "automation/handoffs/":
                self.assertIn(f"Edit({entry})", permissions["deny"])

    def test_a_dot_slash_owned_entry_also_leaves_the_handoff_writable(self) -> None:
        handoff = "automation/handoffs/h.json"
        policy = {"supervisor_owned_paths": ["./automation/handoffs/"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "automation/handoffs").mkdir(parents=True)
            (root / "automation/handoffs/old.json").write_text("{}", encoding="utf-8")
            deny = rp.slice_settings(SLICE, policy, choose("bounded"), handoff, root)["permissions"]["deny"]
        self.assertNotIn("Edit(./automation/handoffs/)", deny)
        self.assertIn("Edit(automation/handoffs/old.json)", deny)

    def test_a_whole_repository_owned_entry_skips_git(self) -> None:
        handoff = "automation/handoffs/h.json"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            (root / ".git/HEAD").write_text("ref", encoding="utf-8")
            (root / "AGENTS.md").write_text("x", encoding="utf-8")
            deny = rp.slice_settings(SLICE, {"supervisor_owned_paths": ["."]}, choose("bounded"), handoff, root)["permissions"][
                "deny"
            ]
        self.assertIn("Edit(AGENTS.md)", deny)
        self.assertNotIn("Edit(.git/HEAD)", deny)
        self.assertIn("Edit(.git/**)", deny)

    def test_an_owned_handoff_directory_stays_denied_whole_without_the_repository_root(self) -> None:
        # The files can't be listed, so fail closed rather than drop the deny.
        policy = {"supervisor_owned_paths": ["./automation/handoffs/"]}
        deny = rp.slice_settings(SLICE, policy, choose("bounded"), "automation/handoffs/h.json")["permissions"]["deny"]
        self.assertIn("Edit(./automation/handoffs/)", deny)

    def test_a_dot_slash_owned_entry_still_lets_the_runner_write_its_handoff(self) -> None:
        policy = {"supervisor_owned_paths": ["./automation/handoffs/"]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "automation/handoffs").mkdir(parents=True)
            deny = rp.slice_settings(SLICE, policy, choose("bounded"), "automation/handoffs/h.json", root)["permissions"]["deny"]
        self.assertNotIn("Edit(./automation/handoffs/)", deny)

    def test_the_runner_may_commit_its_handoff_outside_its_paths(self) -> None:
        # v0.5.2: a consumer that tracks handoffs, with the handoff directory out of allowed_paths so
        # the stray-file check applies, still needs the run to end with a clean status.
        handoff = "automation/handoffs/20261120T000000Z-S-1.json"
        allow = rp.slice_settings(SLICE, POLICY, choose("bounded"), handoff)["permissions"]["allow"]
        self.assertIn(f"Bash(git add {handoff})", allow)
        self.assertNotIn("Bash(git add automation/handoffs/)", allow)
        self.assertNotIn(f"Bash(git add {handoff})", rp.slice_settings(SLICE, POLICY, choose("bounded"))["permissions"]["allow"])
        outside = "/tmp/handoffs/20261120T000000Z-S-1.json"  # a --handoff-dir outside the repository
        outside_allow = rp.slice_settings(SLICE, POLICY, choose("bounded"), outside)["permissions"]["allow"]
        self.assertNotIn(f"Bash(git add {outside})", outside_allow)
        # "/path" in an Edit rule is relative to the settings file; an absolute path needs "//".
        self.assertIn(f"Edit(/{outside})", outside_allow)
        self.assertNotIn(f"Edit({outside})", outside_allow)

    FIXED_DENIES = [
        "Edit(.git/**)",
        "Edit(.claude/**)",
        "Read(~/.ssh/**)",
        "Read(~/.aws/**)",
        "Read(~/.config/**)",
        "WebFetch",
        "WebSearch",
    ]

    def test_an_owned_glob_over_the_handoff_is_denied_file_by_file(self) -> None:
        handoff = "automation/handoffs/h.json"
        root = self.tmp / "repo"
        # src/app.py sits outside the owned glob, so it must not be denied with the glob's files.
        for name in ("automation/handoffs/a.json", "automation/handoffs/sub/b.json", handoff, "src/app.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("{}", encoding="utf-8")
        policy = {"supervisor_owned_paths": ["automation/handoffs/**"]}
        deny = rp.slice_settings(SLICE, policy, choose("bounded"), handoff, root)["permissions"]["deny"]
        self.assertEqual(["Edit(automation/handoffs/a.json)", "Edit(automation/handoffs/sub/b.json)", *self.FIXED_DENIES], deny)

    def test_a_single_star_owned_glob_over_the_handoff_is_denied_file_by_file(self) -> None:
        # The scope gate reads automation/handoffs/* as all of automation/handoffs (resolver.owned_prefix).
        # Denied whole, Edit(automation/handoffs/*) beat the allow rule for the runner's own handoff.
        handoff = "automation/handoffs/h.json"
        root = self.tmp / "repo"
        for name in ("automation/handoffs/a.json", "automation/handoffs/sub/b.json", handoff, "src/app.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("{}", encoding="utf-8")
        policy = {"supervisor_owned_paths": ["automation/handoffs/*"]}
        deny = rp.slice_settings(SLICE, policy, choose("bounded"), handoff, root)["permissions"]["deny"]
        self.assertEqual(["Edit(automation/handoffs/a.json)", "Edit(automation/handoffs/sub/b.json)", *self.FIXED_DENIES], deny)

    def test_a_handoff_spelled_with_dot_slash_or_dot_dot_is_still_the_handoff(self) -> None:
        # As the policy reads paths: ./automation/handoffs/h.json and docs/../automation/handoffs/h.json name
        # automation/handoffs/h.json, so the owned directory is denied file by file and the handoff is spared.
        root = self.tmp / "repo"
        for name in ("automation/handoffs/a.json", "automation/handoffs/h.json"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("{}", encoding="utf-8")
        policy = {"supervisor_owned_paths": ["automation/handoffs/"]}
        for handoff in ("./automation/handoffs/h.json", "docs/../automation/handoffs/h.json"):
            with self.subTest(handoff=handoff):
                deny = rp.slice_settings(SLICE, policy, choose("bounded"), handoff, root)["permissions"]["deny"]
                self.assertEqual(["Edit(automation/handoffs/a.json)", *self.FIXED_DENIES], deny)

    def test_an_owned_entry_outside_the_repository_is_denied_whole_and_never_walked(self) -> None:
        # owned_prefix keeps an absolute entry and "../x", so a walk from them would leave the repository.
        root = self.tmp / "repo"
        (root / "automation/handoffs").mkdir(parents=True)
        (self.tmp / "elsewhere").mkdir()
        (self.tmp / "elsewhere/secret.json").write_text("{}", encoding="utf-8")
        outside = (self.tmp / "elsewhere").as_posix()
        for entry, handoff in ((f"{outside}/", f"{outside}/h.json"), ("../elsewhere/", "../elsewhere/h.json")):
            with self.subTest(entry=entry):
                deny = rp.slice_settings(SLICE, {"supervisor_owned_paths": [entry]}, choose("bounded"), handoff, root)
                self.assertEqual([f"Edit({entry})", *self.FIXED_DENIES], deny["permissions"]["deny"])

    def test_an_owned_entry_spelled_in_another_case_than_the_handoff_stays_denied_whole(self) -> None:
        # The walk's paths are spelled as the entry is, so the handoff could not be told apart from them.
        root = self.tmp / "repo"
        (root / "automation/handoffs").mkdir(parents=True)
        policy = {"supervisor_owned_paths": ["Automation/Handoffs/"]}
        deny = rp.slice_settings(SLICE, policy, choose("bounded"), "automation/handoffs/h.json", root)["permissions"]["deny"]
        self.assertEqual(["Edit(Automation/Handoffs/)", *self.FIXED_DENIES], deny)

    def test_an_owned_entry_that_is_the_handoff_itself_is_not_denied(self) -> None:
        handoff = "automation/handoffs/h.json"
        root = self.tmp / "repo"
        (root / "automation/handoffs").mkdir(parents=True)
        (root / handoff).write_text("{}", encoding="utf-8")
        deny = rp.slice_settings(SLICE, {"supervisor_owned_paths": [handoff]}, choose("bounded"), handoff, root)
        self.assertEqual(self.FIXED_DENIES, deny["permissions"]["deny"])

    def test_the_settings_file_holds_the_slice_settings(self) -> None:
        profile = choose("bounded")
        with rp.runner_environment(SLICE, POLICY, profile, {}) as env:
            text = Path(env[rp.RUNNER_SETTINGS_ENV]).read_text(encoding="utf-8")
        self.assertEqual(rp.slice_settings(SLICE, POLICY, profile), json.loads(text))

    def test_every_runner_gets_the_default_budget(self) -> None:
        with rp.runner_environment(SLICE, POLICY, choose("edits"), {}) as env:
            self.assertEqual("5", env["BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD"])

    def test_a_settings_directory_already_gone_does_not_fail_the_run(self) -> None:
        with rp.runner_environment(SLICE, POLICY, choose("edits"), {}) as env:
            shutil.rmtree(Path(env[rp.RUNNER_SETTINGS_ENV]).parent)
        self.assertFalse(Path(env[rp.RUNNER_SETTINGS_ENV]).exists())

    def test_without_a_handoff_an_owned_directory_stays_denied_whole(self) -> None:
        policy = {"supervisor_owned_paths": ["automation/handoffs/"]}
        self.assertIn("Edit(automation/handoffs/)", rp.slice_settings(SLICE, policy, choose("bounded"))["permissions"]["deny"])

    def test_a_bounded_runner_can_commit_and_check_its_upstream(self) -> None:
        # The RA-SET-009 canary: the sandbox turned the .git deny rule into a write block, so
        # `git commit` failed, and `git rev-list` (the prompt's clean-stop check) was denied.
        settings = rp.slice_settings(SLICE, POLICY, choose("bounded"))
        # Without " *" an entry matches only the bare command, which is why the second canary still failed.
        self.assertEqual(["git add *", "git commit *", "git push"], settings["sandbox"]["excludedCommands"])
        self.assertIn("Bash(git rev-list:*)", settings["permissions"]["allow"])
        self.assertIn("Edit(.git/**)", settings["permissions"]["deny"])  # the file tools still can't touch .git

    def test_the_prompt_lists_what_the_runner_may_run_and_how_to_commit(self) -> None:
        # The third canary: a chained `git add && git commit && git push` stayed in the sandbox and
        # didn't commit, while the same commands run one at a time did.
        settings = rp.slice_settings(SLICE, POLICY, choose("bounded"), "automation/handoffs/h.json")
        notes = rp.runner_notes(settings)
        self.assertTrue(notes.startswith("## What you may run\n"))
        for rule in settings["permissions"]["allow"]:
            self.assertIn(f"- `{rule}`", notes)
        self.assertIn("as separate commands", notes)
        self.assertIn("outside this run's sandbox", notes)
        self.assertNotIn("sandbox", rp.runner_notes(rp.slice_settings(SLICE, POLICY, choose("edits"))))

    def test_ps14_bounded_fails_closed_without_its_sandbox(self) -> None:
        sandbox = rp.slice_settings(SLICE, POLICY, choose("bounded"))["sandbox"]
        self.assertEqual(
            (True, True, False), (sandbox["enabled"], sandbox["failIfUnavailable"], sandbox["allowUnsandboxedCommands"])
        )
        self.assertEqual([], sandbox["network"]["allowedDomains"])
        self.assertNotIn("sandbox", rp.slice_settings(SLICE, POLICY, choose("edits")))

    def test_ps15_the_settings_file_lives_outside_the_repository_and_is_removed(self) -> None:
        with rp.runner_environment(SLICE, POLICY, choose("edits"), {}) as env:
            path = Path(env[rp.RUNNER_SETTINGS_ENV])
            self.assertTrue(path.exists())
            self.assertNotIn(REPO_ROOT, path.resolve().parents)
            self.assertEqual("acceptEdits", env[rp.RUNNER_MODE_ENV])
        self.assertFalse(path.exists())

    def test_custom_passes_the_operators_file_and_no_mode(self) -> None:
        environ = {"BOUNDROOM_CLAUDE_SETTINGS": "/etc/mine.json"}
        with rp.runner_environment(SLICE, POLICY, rp.choose({"runner_profile": "custom"}, environ, None), environ) as env:
            self.assertEqual("/etc/mine.json", env[rp.RUNNER_SETTINGS_ENV])
            self.assertNotIn(rp.RUNNER_MODE_ENV, env)


class RunAgentTests(TempCase):
    """run_agent.sh passes the profile to Claude Code, and keeps today's flags without one."""

    def run_claude(self, **extra: str) -> list[str]:
        result = self.launch_claude(**extra)
        self.assertEqual(0, result.returncode, result.stderr)
        return (self.tmp / "args.txt").read_text(encoding="utf-8").split("\n")

    def launch_claude(self, **extra: str) -> subprocess.CompletedProcess[str]:
        capture = self.tmp / "args.txt"
        capture.unlink(missing_ok=True)
        fake = self.tmp / "claude"
        fake.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{capture}"\n', encoding="utf-8")
        fake.chmod(0o755)
        repo = self.tmp / "repo"
        (repo / ".git").mkdir(parents=True, exist_ok=True)  # called once per subtest
        (self.tmp / "prompt.md").write_text("prompt", encoding="utf-8")
        (self.tmp / "context.json").write_text("{}", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("BOUNDROOM_", "REPO_AUTOMATION_"))}
        env.update({"FAKE_PS_TREE": "", "BOUNDROOM_AGENT_RUNNER": "claude", "BOUNDROOM_CLAUDE_BIN": str(fake), **extra})
        result = subprocess.run(
            [str(RUN_AGENT), "--repo-root", str(repo), "--prompt-file", str(self.tmp / "prompt.md"),
             "--context-file", str(self.tmp / "context.json"), "--handoff-file", str(self.tmp / "handoff.json"), "--slice-id", "S-1"],
            env=env, capture_output=True, text=True, cwd=REPO_ROOT,
        )  # fmt: skip
        return result

    def test_a_profile_sets_mode_settings_and_budget(self) -> None:
        args = self.run_claude(
            BOUNDROOM_CLAUDE_RUNNER_SETTINGS="/tmp/s.json",
            BOUNDROOM_CLAUDE_RUNNER_MODE="dontAsk",
            BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD="5",
        )
        for flag, value in (("--settings", "/tmp/s.json"), ("--permission-mode", "dontAsk"), ("--max-budget-usd", "5")):
            self.assertEqual(value, args[args.index(flag) + 1])
            self.assertEqual(1, args.count(flag), flag)

    def test_without_a_profile_the_runner_is_bounded_by_the_default_ceiling_and_cap(self) -> None:
        # No slice to build an allowlist from, so not dontAsk (it would deny every edit, the handoff
        # included): the mode of the default ceiling, edits, which in --print denies whatever it
        # would ask about. And the same cap a profile gets.
        ceiling_mode = rp.MODES[rp.choose({"runner_profile": "edits"}, {}, None).ceiling]
        self.assertEqual("acceptEdits", ceiling_mode)
        for extra in ({}, {"BOUNDROOM_CLAUDE_ISOLATED": "1"}):
            with self.subTest(**extra):
                args = self.run_claude(**extra)
                self.assertEqual(ceiling_mode, args[args.index("--permission-mode") + 1])
                self.assertEqual(str(rp.DEFAULT_BUDGET_USD), args[args.index("--max-budget-usd") + 1])
                self.assertEqual(1, args.count("--max-budget-usd"))
                self.assertNotIn("bypassPermissions", args)
                self.assertNotIn("--dangerously-skip-permissions", args)
                self.assertNotIn("--settings", args)

    def test_an_explicit_mode_is_kept_and_still_capped(self) -> None:
        for mode in ("bypassPermissions", "dontAsk"):
            with self.subTest(mode=mode):
                args = self.run_claude(BOUNDROOM_CLAUDE_PERMISSION_MODE=mode)
                self.assertEqual(mode, args[args.index("--permission-mode") + 1])
                self.assertEqual(1, args.count("--permission-mode"))
                self.assertEqual(str(rp.DEFAULT_BUDGET_USD), args[args.index("--max-budget-usd") + 1])
                self.assertNotIn("--settings", args)

    def test_the_operator_sets_the_cap_outside_a_profile(self) -> None:
        args = self.run_claude(BOUNDROOM_CLAUDE_PERMISSION_MODE="bypassPermissions", BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD="12.5")
        self.assertEqual("bypassPermissions", args[args.index("--permission-mode") + 1])
        self.assertEqual("12.5", args[args.index("--max-budget-usd") + 1])
        self.assertEqual(1, args.count("--max-budget-usd"))

    PROFILE = {"BOUNDROOM_CLAUDE_RUNNER_SETTINGS": "/tmp/s.json", "BOUNDROOM_CLAUDE_RUNNER_MODE": "dontAsk"}

    def test_no_turn_cap_unless_the_operator_sets_one(self) -> None:
        # Unset, or set empty, there's no cap: the default is the owner's to choose from measured turns.
        for extra in ({}, self.PROFILE, {"BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS": ""}):
            with self.subTest(**extra):
                self.assertNotIn("--max-turns", self.run_claude(**extra))

    def test_a_turn_cap_reaches_claude_code_with_a_profile(self) -> None:
        args = self.run_claude(**self.PROFILE, BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS="40")
        self.assertEqual("40", args[args.index("--max-turns") + 1])
        self.assertEqual(1, args.count("--max-turns"))
        self.assertEqual("/tmp/s.json", args[args.index("--settings") + 1])

    def test_the_largest_turn_cap_is_accepted(self) -> None:
        args = self.run_claude(BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS="100000")
        self.assertEqual("100000", args[args.index("--max-turns") + 1])

    def test_a_turn_cap_reaches_claude_code_without_a_profile(self) -> None:
        for extra in ({}, {"BOUNDROOM_CLAUDE_PERMISSION_MODE": "bypassPermissions"}):
            with self.subTest(**extra):
                args = self.run_claude(**extra, BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS="1")
                self.assertEqual("1", args[args.index("--max-turns") + 1])
                self.assertEqual(1, args.count("--max-turns"))
                self.assertNotIn("--settings", args)

    def test_a_turn_cap_that_is_not_a_positive_integer_is_refused_before_claude_starts(self) -> None:
        for bad in (
            "0",
            "00",
            "07",
            "-3",
            "1.5",
            "abc",
            " 4",
            "4 ",
            "4 --dangerously-skip-permissions",
            "100001",
            "4000000000",
            "18446744073709551617",
        ):
            for extra in ({}, self.PROFILE):
                with self.subTest(value=bad, profile=bool(extra)):
                    result = self.launch_claude(**extra, BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS=bad)
                    self.assertEqual(64, result.returncode, result.stderr)
                    self.assertIn("BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS must be a positive integer", result.stderr)
                    self.assertFalse((self.tmp / "args.txt").exists(), "Claude Code started anyway")


class NestedRunTests(TempCase):
    """PS-20: with the slice variable set, or the run lock held, nothing starts another run."""

    def queue(self) -> Path:
        path = self.tmp / "slices.json"
        shutil.copy(REPO_ROOT / "automation/examples/example-slices.json", path)
        return path

    def invoke(self, script: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        base = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "XDG_STATE_HOME": str(self.tmp / "state")}
        # The board CLI runs as a module; the entry points run as scripts.
        target = ["-m", script] if not script.endswith(".py") else [str(REPO_ROOT / script)]
        return subprocess.run(
            [sys.executable, *target, *args], env={**base, **env}, capture_output=True, text=True, cwd=REPO_ROOT
        )

    def test_run_next_refuses_inside_a_slice_by_every_name(self) -> None:
        queue = self.queue()
        before = queue.read_bytes()
        for name in rp.NESTED_RUN_ENV:
            with self.subTest(name=name):
                result = self.invoke("automation/supervisor/run_next.py", "--queue", str(queue), "--dry-run", **{name: "S-9"})
                self.assertEqual(78, result.returncode, result.stderr)
                self.assertIn(name, result.stderr)
        self.assertEqual(before, queue.read_bytes())

    def test_run_next_refuses_while_another_run_holds_the_lock(self) -> None:
        queue = self.queue()
        before = queue.read_bytes()
        lock = rp.lock_path({"XDG_STATE_HOME": str(self.tmp / "state")})
        lock.parent.mkdir(parents=True)
        with lock.open("a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            result = self.invoke("automation/supervisor/run_next.py", "--queue", str(queue))
        self.assertEqual(78, result.returncode, result.stderr)
        self.assertIn("holds", result.stderr)
        self.assertEqual(before, queue.read_bytes())

    def test_evaluate_handoff_refuses_inside_a_slice_unless_dry_run(self) -> None:
        args = ("--slice-id", "S-1", "--handoff", "h.json", "--base-sha", "a", "--head-sha", "b", "--queue", str(self.queue()))
        refused = self.invoke("automation/supervisor/evaluate_handoff.py", *args, BOUNDROOM_SUPERVISOR_SLICE_ID="S-9")
        self.assertEqual(78, refused.returncode, refused.stderr)
        dry = self.invoke("automation/supervisor/evaluate_handoff.py", *args, "--dry-run", BOUNDROOM_SUPERVISOR_SLICE_ID="S-9")
        self.assertNotIn("supervised slice", dry.stderr)

    def test_board_writes_refuse_inside_a_slice_but_reads_work(self) -> None:
        board = self.tmp / "board"
        self.assertEqual(0, self.invoke("automation.supervisor.local_board", "--board", str(board), "init").returncode)
        before = (board / "board.db").read_bytes() if (board / "board.db").exists() else None
        refused = self.invoke(
            "automation.supervisor.local_board", "--board", str(board), "add", "task", BOUNDROOM_SUPERVISOR_SLICE_ID="S-9"
        )
        self.assertEqual(78, refused.returncode, refused.stderr)
        listed = self.invoke(
            "automation.supervisor.local_board", "--board", str(board), "list", BOUNDROOM_SUPERVISOR_SLICE_ID="S-9"
        )
        self.assertEqual(0, listed.returncode, listed.stderr)
        if before is not None:
            self.assertEqual(before, (board / "board.db").read_bytes())

    def test_ps13_a_refused_profile_stops_before_the_claim(self) -> None:
        queue = self.queue()
        before = queue.read_bytes()
        result = self.invoke("automation/supervisor/run_next.py", "--queue", str(queue), "--runner-profile", "unbounded")
        self.assertEqual(78, result.returncode, result.stderr)
        self.assertIn("BOUNDROOM_CLAUDE_ISOLATED", result.stderr)
        self.assertEqual(before, queue.read_bytes())


if __name__ == "__main__":
    unittest.main()
