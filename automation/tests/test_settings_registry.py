"""The settings registry is complete and matches today's behavior (SPEC-008 PS-1 to PS-4, PS-10).

Each test compares the registry with the code it describes, so a new flag, variable or policy field
can't appear without a registry entry, and the registry can't claim a default the code doesn't use.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import unittest
from pathlib import Path

from pydantic import BaseModel

from automation.context.memory import MemoryConfig
from automation.schemas.models import SliceQueue
from automation.schemas.models import RepositoryTelemetry
from automation.supervisor import (
    evaluate_handoff,
    kanban_projection,
    operator_status,
    run_lanes,
    run_next,
    runner_profile,
    settings,
    telemetry_settings,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_AGENT = REPO_ROOT / "automation/supervisor/run_agent.sh"
SYNC_TOOL = REPO_ROOT / "Tools/boundroom-sync.sh"
ENV_NAME = re.compile(r"\b(?:BOUNDROOM|REPO_AUTOMATION|OWLORY)_[A-Z0-9_]*[A-Z0-9]\b")
# Defaults that runner_profile.choose applies, rather than the parser (SPEC-008 RA-SET-010).
APPLIED_IN_CODE = {"claude_profile": runner_profile.DEFAULT_PROFILE, "claude_profile_ceiling": settings.COMPUTED}
# Flags in skill text that belong to other tools, not to Boundroom's entry points. The settings
# view's own flags choose a view; they aren't settings.
OTHER_TOOLS_FLAGS = {"--help", "--match-head-commit", "--tags", "--all", "--json", "--explain"}


def parser_options(parser: argparse.ArgumentParser) -> set[str]:
    return {option for action in parser._actions for option in action.option_strings if option not in ("-h", "--help")}


def sync_options() -> set[str]:
    result = subprocess.run([str(SYNC_TOOL), "--help"], capture_output=True, text=True, check=True)
    return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", result.stdout)) - {"--help"}


class RegistryIntegrityTests(unittest.TestCase):
    def test_ids_variables_and_options_are_unique(self) -> None:
        ids = [setting.id for setting in settings.SETTINGS]
        self.assertEqual(len(ids), len(set(ids)))
        names = [name for setting in settings.SETTINGS for name in setting.env_names]
        self.assertEqual(len(names), len(set(names)), "a variable maps to two settings")
        for entry_point in settings.ENTRY_POINTS:
            spellings = [
                option
                for setting in settings.SETTINGS
                for flag in setting.flags
                if flag.entry_point == entry_point
                for option in flag.options
            ]
            self.assertEqual(len(spellings), len(set(spellings)), entry_point)

    def test_every_entry_is_well_formed(self) -> None:
        for setting in settings.SETTINGS:
            with self.subTest(setting=setting.id):
                self.assertIn(setting.klass, settings.CLASSES)
                self.assertIn(setting.repository_rule, settings.REPOSITORY_RULES)
                self.assertTrue(setting.description.strip())
                self.assertTrue(setting.flags or setting.env or setting.repository_fields, "a setting with no source")
                self.assertEqual(setting.repository_rule != "never", bool(setting.repository_fields))
                if setting.choices and setting.default not in (None, settings.COMPUTED):
                    self.assertIn(setting.default, setting.choices)
                if setting.only_when:
                    self.assertIn(setting.only_when[0], settings.BY_ID)


class CompletenessTests(unittest.TestCase):
    def test_ps1_every_flag_of_every_entry_point_is_registered(self) -> None:
        parsers: dict[settings.EntryPoint, set[str]] = {
            "run_next": parser_options(run_next.build_parser()),
            "run_lanes": parser_options(run_lanes.build_parser()),
            "evaluate_handoff": parser_options(evaluate_handoff.build_parser()),
            "kanban_projection": parser_options(kanban_projection.build_parser()),
            "operator_status": parser_options(operator_status.build_parser()),
            "sync": sync_options(),
        }
        for entry_point, options in parsers.items():
            with self.subTest(entry_point=entry_point):
                self.assertEqual(options, set(settings.flags_for(entry_point)))

    def test_ps2_every_variable_the_code_reads_is_registered(self) -> None:
        found: set[str] = set()
        for root in (REPO_ROOT / "automation", REPO_ROOT / "Tools"):
            for path in root.rglob("*"):
                if path.suffix in {".py", ".sh"} and path.is_file():
                    found |= set(ENV_NAME.findall(path.read_text(encoding="utf-8")))
        # run_agent.sh builds the removed names it refuses from a list of suffixes, so they aren't written out.
        suffixes = re.search(r"for removed_suffix in (.*?); do", RUN_AGENT.read_text(encoding="utf-8"), re.S)
        assert suffixes is not None
        refused = {f"REPO_AUTOMATION_{suffix}" for suffix in suffixes.group(1).replace("\\\n", " ").split()}
        found |= refused
        registered = set(settings.env_names()) | set(settings.removed_env_names())
        self.assertEqual(set(), found - registered, "variables with no registry entry")
        # run_agent.sh refuses exactly the removed names an operator set, as run_next and run_lanes do.
        operator_removed = {
            name
            for name, setting in settings.removed_env_names().items()
            if setting.id not in settings.SUPERVISOR_EXPORTS and name.startswith("REPO_AUTOMATION_")
        }
        self.assertEqual(operator_removed, refused)

    def test_ps3_every_policy_overlay_and_memory_field_is_registered_or_explained(self) -> None:
        def fields(model: type[BaseModel], prefix: str) -> set[str]:
            return {f"{prefix}.{name}" for name in model.model_fields}

        known = set(settings.repository_fields()) | set(settings.NOT_SETTINGS)
        policy_model = SliceQueue.model_fields["policy"].annotation
        assert isinstance(policy_model, type) and issubclass(policy_model, BaseModel)
        budgets_model = MemoryConfig.model_fields["budgets"].annotation
        assert isinstance(budgets_model, type) and issubclass(budgets_model, BaseModel)
        expected = (
            fields(SliceQueue, "queue") - {"queue.policy"}
            | fields(policy_model, "queue.policy")
            | fields(kanban_projection.KanbanOverlay, "overlay")
            | fields(policy_model, "overlay.policy")
            | fields(RepositoryTelemetry, "queue.policy.telemetry")
            | fields(RepositoryTelemetry, "overlay.policy.telemetry")
            | fields(MemoryConfig, "memory")
            | fields(budgets_model, "memory.budgets")
        )
        self.assertEqual(set(), expected - known, "fields with no registry entry")
        self.assertEqual(set(), known - expected, "registry entries for fields that don't exist")

    def test_runner_attribution_defaults_to_claude_codes_own_and_only_the_queue_changes_it(self) -> None:
        """No flag or variable changes a runner's attribution: only a reviewed change to the queue."""
        setting = settings.BY_ID["runner_attribution"]
        self.assertIs(True, setting.default)
        self.assertEqual(("queue.policy.runner_attribution", "overlay.policy.runner_attribution"), setting.repository_fields)
        self.assertEqual((), setting.flags)
        self.assertEqual((), setting.env_names)
        self.assertIsNone(setting.operator_file)

    def test_every_operator_file_key_is_registered(self) -> None:
        registered = {setting.operator_file for setting in settings.SETTINGS if setting.operator_file}
        expected = {f"telemetry.json:{name}" for name in telemetry_settings.OperatorTelemetry.model_fields}
        self.assertEqual(expected, registered)

    def test_ps4_every_flag_a_skill_mentions_is_registered(self) -> None:
        registered = {option for entry_point in settings.ENTRY_POINTS for option in settings.flags_for(entry_point)}
        for skill in sorted((REPO_ROOT / "plugins/boundroom/skills").glob("*/SKILL.md")):
            mentioned = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", skill.read_text(encoding="utf-8")))
            with self.subTest(skill=skill.parent.name):
                self.assertEqual(set(), mentioned - registered - OTHER_TOOLS_FLAGS)


# Each Claude Code userConfig option and the registry setting it supplies (SPEC-008 RA-SET-006).
USER_CONFIG = {
    "claude_profile": "claude_profile",
    "claude_profile_ceiling": "claude_profile_ceiling",
    "telemetry": "telemetry_mode",
    "telemetry_capture": "telemetry_capture",
    "telemetry_runner": "telemetry_runner",
}


class UserConfigTests(unittest.TestCase):
    """PS-4: every userConfig option maps to a setting that qualifies, and the skill passes it."""

    def setUp(self) -> None:
        manifest = json.loads((REPO_ROOT / "plugins/boundroom/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.options = manifest.get("userConfig", {})
        # Every skill that runs a slice passes the user's standing choices to the supervisor it runs.
        self.skills = {
            name: (REPO_ROOT / f"plugins/boundroom/skills/{name}/SKILL.md").read_text(encoding="utf-8")
            for name in ("boundroom-run-next", "boundroom-run-lanes")
        }

    def test_every_option_maps_to_a_qualifying_setting(self) -> None:
        self.assertEqual(set(USER_CONFIG), set(self.options))
        for key, setting_id in USER_CONFIG.items():
            setting = settings.BY_ID[setting_id]
            with self.subTest(option=key):
                self.assertIn(setting.klass, ("security", "essential"))
                self.assertFalse(setting.secret)
                # Reachable without Claude Code, so Codex and Hermes users aren't left without it.
                self.assertTrue(any(flag.entry_point == "run_next" for flag in setting.flags))

    def test_no_option_has_a_default_or_holds_a_secret(self) -> None:
        """An empty option changes nothing, so telemetry is off until the user sets it (owner's decision)."""
        for key, option in self.options.items():
            with self.subTest(option=key):
                self.assertNotIn("default", option)
                self.assertNotIn("header", key)
                self.assertEqual("string", option["type"])

    def test_the_skill_passes_each_option_with_its_settings_flag(self) -> None:
        for key, setting_id in USER_CONFIG.items():
            flag = next(f.options[0] for f in settings.BY_ID[setting_id].flags if f.entry_point == "run_next")
            for name, text in self.skills.items():
                with self.subTest(option=key, skill=name):
                    self.assertIn(f"`{flag}` `${{user_config.{key}}}`", text)


class DefaultsTests(unittest.TestCase):
    """PS-10: the registry's defaults are the ones the code uses today."""

    def test_flag_defaults_match_the_parsers(self) -> None:
        parsers: dict[settings.EntryPoint, argparse.ArgumentParser] = {
            "run_next": run_next.build_parser(),
            "run_lanes": run_lanes.build_parser(),
            "evaluate_handoff": evaluate_handoff.build_parser(),
            "kanban_projection": kanban_projection.build_parser(),
            "operator_status": operator_status.build_parser(),
        }
        for entry_point, parser in parsers.items():
            by_option = settings.flags_for(entry_point)
            for action in parser._actions:
                if not action.option_strings or action.dest == "help":
                    continue
                setting = by_option[action.option_strings[0]]
                with self.subTest(entry_point=entry_point, setting=setting.id):
                    if setting.repository_fields:
                        # The repository supplies the value when the flag is absent; the flag has no default.
                        self.assertIsNone(action.default)
                    elif action.default is not None:
                        self.assertEqual(setting.default, action.default)
                    elif setting.id in APPLIED_IN_CODE:
                        # The flag has no default because the profile's default is applied when it's chosen.
                        self.assertEqual(APPLIED_IN_CODE[setting.id], setting.default)
                    else:
                        self.assertIsNone(setting.default)

    def test_variable_defaults_match_run_agent(self) -> None:
        text = RUN_AGENT.read_text(encoding="utf-8")
        checked = set()
        for name, default in re.findall(r"\$\{(BOUNDROOM_[A-Z_]+):-((?:[^{}]|\{[^{}]*\})*)\}", text):
            setting = settings.env_names()[name]
            with self.subTest(variable=name):
                if default.startswith("$("):
                    self.assertEqual(settings.COMPUTED, setting.default)
                elif default == "":
                    self.assertIsNone(setting.default)
                else:
                    self.assertEqual(default, setting.default)
            checked.add(name)
        for name, default in re.findall(r'os\.environ\.get\("(BOUNDROOM_[A-Z_]+)", "([^"]*)"\)', text):
            with self.subTest(variable=name):
                self.assertEqual(default, settings.env_names()[name].default)
            checked.add(name)
        self.assertIn("BOUNDROOM_CLAUDE_PERMISSION_MODE", checked)
        self.assertIn("BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD", checked)
        # No turn cap by default: choosing one is the owner's budget decision, from measured turns.
        self.assertIn("BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS", checked)
        self.assertIsNone(settings.BY_ID["claude_runner_max_turns"].default)
        self.assertEqual("acceptEdits", settings.BY_ID["claude_permission_mode"].default)


if __name__ == "__main__":
    unittest.main()
