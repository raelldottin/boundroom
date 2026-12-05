"""The suite's git starts no background maintenance, so "writes nothing" snapshots of .git stay stable."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMIT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "x"]


def traced_commit(repo: Path, **env: str) -> str:
    environ = {**os.environ, **env, "GIT_TRACE": "1"}
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, env=environ)
    (repo / "f.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True, env=environ)
    result = subprocess.run(["git", "-C", str(repo), *COMMIT], check=True, capture_output=True, text=True, env=environ)
    return result.stderr


@pytest.mark.parametrize(
    "env", [{}, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}], ids=["inherited", "no-global"]
)
def test_a_commit_starts_no_background_maintenance(tmp_path, env):
    trace = traced_commit(tmp_path / "repo", **env)
    assert "maintenance run" not in trace
    assert "gc --auto" not in trace


def test_the_lanes_fixture_keeps_git_quiet(tmp_path, monkeypatch):
    # isolate_environment removes every inherited GIT_ variable, the suite's quiet-git settings included.
    from automation.tests.run_lanes_fixtures import isolate_environment

    isolate_environment(monkeypatch, tmp_path / "state")
    trace = traced_commit(tmp_path / "repo")
    assert "maintenance run" not in trace
    assert "gc --auto" not in trace


def leaked_hooks(tmp_path: Path) -> Path:
    """A hooks directory whose every commit hook fails, as a consumer's pre-push could leak in."""
    hooks = tmp_path / "leaked-hooks"
    hooks.mkdir()
    for name in ("pre-commit", "commit-msg"):
        hook = hooks / name
        hook.write_text("#!/bin/sh\necho 'a leaked hook ran' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    return hooks


@pytest.mark.parametrize("channel", ["parameters", "count"])
def test_git_config_a_caller_injects_does_not_reach_the_suites_git(tmp_path, channel):
    # `git -c core.hooksPath=... push` passes the setting to its pre-push hook in
    # GIT_CONFIG_PARAMETERS, and a consumer's hook runs this suite. Every git a test started would
    # then run the consumer's hooks. GIT_CONFIG_COUNT carries settings the same way.
    hooks = leaked_hooks(tmp_path)
    if channel == "parameters":
        injected = {"GIT_CONFIG_PARAMETERS": f"'core.hookspath'='{hooks}'"}
    else:
        injected = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": str(hooks)}
    environ = {name: value for name, value in os.environ.items() if not name.startswith("GIT_CONFIG")}
    environ.update(injected)
    probe = "test_suite_git_environment.py::test_a_commit_starts_no_background_maintenance"

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist", f"automation/tests/{probe}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=environ,
        timeout=300,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "a leaked hook ran" not in completed.stdout + completed.stderr


def test_isolating_drops_injected_settings_and_keeps_the_quiet_ones():
    from automation.tests import quiet_git

    environ = {
        "GIT_CONFIG_PARAMETERS": "'core.hookspath'='/x'",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": "/x",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "!secret",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "HOME": "/home/t",
    }

    quiet_git.isolate(environ)

    assert environ == {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "HOME": "/home/t",
        "GIT_CONFIG_COUNT": str(len(quiet_git.QUIET_GIT)),
        **{f"GIT_CONFIG_KEY_{i}": key for i, (key, _) in enumerate(quiet_git.QUIET_GIT)},
        **{f"GIT_CONFIG_VALUE_{i}": value for i, (_, value) in enumerate(quiet_git.QUIET_GIT)},
    }
