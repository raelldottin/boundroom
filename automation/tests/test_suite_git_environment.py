"""The suite's git starts no background maintenance, so "writes nothing" snapshots of .git stay stable."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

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
