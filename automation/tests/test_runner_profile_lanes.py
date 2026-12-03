"""A lane's runner may not push (SPEC-014 "A lane's workspace"): its settings, its environment, and Git itself.

``run_lanes`` starts three kinds of runner, a lane's, a child lane's and a parent's revision session,
and each gets ``lane_settings`` and ``lane_environment``. ``run_next``'s runner gets neither, and its
settings stay byte for byte what they were. The push tests run real ``git push`` commands against a
local bare remote, with a control run that pushes, so a test that can't push for another reason fails.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from automation.supervisor import runner_profile as rp

SLICE = {"slice_id": "S-1", "allowed_paths": ["src/**", "docs/guide.md"], "required_validations": ["make test"]}
POLICY = {"supervisor_owned_paths": ["automation/queue/**", "AGENTS.md"]}
HANDOFF = "automation/handoffs/h.json"

# run_next's bounded settings for SLICE, as main produced them before lanes existed: byte for byte, they mustn't change.
RUN_NEXT_BOUNDED = {
    "permissions": {
        "allow": [
            "Edit(src/**)",
            "Edit(docs/guide.md)",
            "Edit(automation/handoffs/h.json)",
            "Bash(make test)",
            "Bash(git status)",
            "Bash(git diff:*)",
            "Bash(git rev-list:*)",
            "Bash(git commit:*)",
            "Bash(git push)",
            "Bash(git add src/**)",
            "Bash(git add docs/guide.md)",
            "Bash(git add automation/handoffs/h.json)",
        ],
        "deny": [
            "Edit(automation/queue/**)",
            "Edit(AGENTS.md)",
            "Edit(.git/**)",
            "Edit(.claude/**)",
            "Read(~/.ssh/**)",
            "Read(~/.aws/**)",
            "Read(~/.config/**)",
            "WebFetch",
            "WebSearch",
        ],
        "defaultMode": "dontAsk",
    },
    "sandbox": {
        "enabled": True,
        "failIfUnavailable": True,
        "allowUnsandboxedCommands": False,
        "excludedCommands": ["git add *", "git commit *", "git push"],
        "network": {"allowedDomains": []},
    },
}
RUN_NEXT_NOTES_END = (
    'Run `git add`, `git commit` and `git push` as separate commands. Give the commit message as `-m "..."` with a '
    "plain quoted string. A command joined with `&&` or `;`, or one using `$(...)`, a heredoc or a redirect, is matched "
    "as a whole and may be denied.\nThose three git commands run outside this run's sandbox only in that plain form. "
    "Inside it, `.git` can't be written, so a commit fails.\n"
)


def profile(name: str, parent: Optional[str] = None) -> rp.RunnerProfile:
    environ = {"BOUNDROOM_CLAUDE_ISOLATED": "1"} if name == "unbounded" or parent == "bypassPermissions" else {}
    return rp.choose({"runner_profile": name}, environ, parent)


# Every profile the supervisor writes a settings file for: by name, and as a parent session resolves it.
PROFILES = {
    "bounded": profile("bounded"),
    "edits": profile("edits"),
    "unbounded": profile("unbounded"),
    "parent, no Claude Code parent (bounded with the sandbox)": profile("parent", None),
    "parent, acceptEdits": profile("parent", "acceptEdits"),
    "parent, bypassPermissions": profile("parent", "bypassPermissions"),
    "parent, manual": profile("parent", "manual"),
}


def lane_view(settings: dict) -> dict:
    """What a lane's settings must be, from run_next's: no push allowed or excluded from the sandbox, and push denied."""
    expected = json.loads(json.dumps(settings))
    expected["permissions"]["allow"] = [rule for rule in expected["permissions"]["allow"] if rule != "Bash(git push)"]
    expected["permissions"]["deny"] += ["Bash(git push)", "Bash(git push:*)", "Bash(git send-pack:*)"]
    if "sandbox" in expected:
        expected["sandbox"]["excludedCommands"] = ["git add *", "git commit *"]
    return expected


# --- settings --------------------------------------------------------------------------------------


def test_run_next_settings_and_notes_are_unchanged_byte_for_byte():
    settings = rp.slice_settings(SLICE, POLICY, PROFILES["bounded"], HANDOFF)
    assert json.dumps(settings, indent=2) == json.dumps(RUN_NEXT_BOUNDED, indent=2)
    assert rp.runner_notes(settings).endswith("\n\n" + RUN_NEXT_NOTES_END)


def test_a_queue_that_turns_runner_attribution_off_gets_exactly_the_354_settings():
    """``"runner_attribution": false``, as Boundroom's own queues set it: the RA-LANE-011 value, after permissions."""
    settings = rp.slice_settings(SLICE, {**POLICY, "runner_attribution": False}, PROFILES["bounded"], HANDOFF)
    expected = {
        "permissions": RUN_NEXT_BOUNDED["permissions"],
        "attribution": {"commit": "", "pr": "", "sessionUrl": False},
        "sandbox": RUN_NEXT_BOUNDED["sandbox"],
    }
    assert json.dumps(settings, indent=2) == json.dumps(expected, indent=2)


@pytest.mark.parametrize("name", PROFILES)
def test_a_lane_runner_s_settings_are_run_next_s_without_push(name):
    chosen = PROFILES[name]
    run_next = rp.slice_settings(SLICE, POLICY, chosen, HANDOFF)
    lane = rp.slice_settings(SLICE, POLICY, chosen, HANDOFF, lane=True)
    assert lane == lane_view(run_next)
    assert "Bash(git push)" in run_next["permissions"]["allow"]  # the control: run_next's runner may push


@pytest.mark.parametrize("name", PROFILES)
def test_a_lane_runner_s_notes_name_no_push(name):
    notes = rp.runner_notes(rp.slice_settings(SLICE, POLICY, PROFILES[name], HANDOFF, lane=True))
    assert "push" not in notes
    assert "Run `git add` and `git commit` as separate commands." in notes
    sandboxed = "sandbox" in rp.slice_settings(SLICE, POLICY, PROFILES[name], HANDOFF)
    assert ("Those two git commands run outside this run's sandbox" in notes) is sandboxed


def test_a_push_validation_or_any_push_rule_is_left_out_and_the_input_is_unchanged():
    settings = rp.slice_settings(
        {**SLICE, "required_validations": ["make test", "git push --dry-run origin HEAD", "git push:x"]},
        POLICY,
        PROFILES["bounded"],
        HANDOFF,
    )
    settings["permissions"]["allow"].append("Bash(git push:*)")
    settings["sandbox"]["excludedCommands"].append("git push --force *")
    before = json.loads(json.dumps(settings))
    lane = rp.lane_settings(settings)
    assert [rule for rule in lane["permissions"]["allow"] if "push" in rule] == []
    assert lane["sandbox"]["excludedCommands"] == ["git add *", "git commit *"]
    assert settings == before


def test_push_deny_rules_already_there_are_not_repeated():
    settings = {"permissions": {"allow": [], "deny": ["Bash(git push)"]}}
    assert rp.lane_settings(settings) == {
        "permissions": {"allow": [], "deny": ["Bash(git push)", "Bash(git push:*)", "Bash(git send-pack:*)"]}
    }


def test_a_lane_runner_s_settings_file_holds_the_lane_settings():
    chosen = PROFILES["bounded"]
    with rp.runner_environment(SLICE, POLICY, chosen, {}, handoff=HANDOFF, lane=True) as env:
        written = json.loads(Path(env[rp.RUNNER_SETTINGS_ENV]).read_text(encoding="utf-8"))
    assert written == rp.slice_settings(SLICE, POLICY, chosen, HANDOFF, lane=True)


# --- environment -----------------------------------------------------------------------------------

LANE_PARAMETERS = (
    "'push.default'='nothing' 'push.autoSetupRemote'='false' 'remote.pushDefault'='boundroom-lane-no-push' "
    "'url./dev/null/boundroom-lane-no-push/.pushInsteadOf'=''"
)


def test_a_lane_runner_s_environment_adds_the_no_push_configuration():
    environ = {"PATH": "/bin", "GIT_CONFIG_COUNT": "1"}
    env = rp.lane_environment(environ)
    assert env == {"PATH": "/bin", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_PARAMETERS": LANE_PARAMETERS}
    assert environ == {"PATH": "/bin", "GIT_CONFIG_COUNT": "1"}


def test_the_no_push_configuration_follows_inherited_git_c_settings_so_it_wins():
    env = rp.lane_environment({"GIT_CONFIG_PARAMETERS": " 'push.default=current' "})
    assert env["GIT_CONFIG_PARAMETERS"] == "'push.default=current' " + LANE_PARAMETERS


def test_each_remote_s_push_urls_are_cleared_replaced_and_rewritten_with_names_quoted_as_git_reads_them():
    remotes = rp.Remotes(names=("origin", "it's"), urls=("https://h/o.git", "ssh://h/i"), push_urls=("ssh://h/o", "ssh://h/i"))
    env = rp.lane_environment({}, remotes)
    assert env["GIT_CONFIG_PARAMETERS"] == (
        LANE_PARAMETERS + " 'remote.origin.pushurl'='' 'remote.origin.pushurl'='/dev/null/boundroom-lane-no-push/origin'"
        " 'remote.it'\\''s.pushurl'='' 'remote.it'\\''s.pushurl'='/dev/null/boundroom-lane-no-push/it'\\''s'"
        # ssh://h/i begins a fetch URL, so rewriting it would stop fetching: only the first rule closes it.
        " 'url./dev/null/boundroom-lane-no-push/.insteadOf'='ssh://h/o'"
    )


def test_the_remotes_a_repository_configures_are_listed(lane_repo, tmp_path):
    work, remote, env = lane_repo
    git(work, "remote", "add", "a=b", str(tmp_path / "elsewhere.git"), env=env)
    git(work, "config", "remote.a=b.pushurl", str(tmp_path / "pushed.git"), env=env)
    assert rp.configured_remotes(work, env) == rp.Remotes(
        names=("origin", "a=b"), urls=(str(remote), str(tmp_path / "elsewhere.git")), push_urls=(str(tmp_path / "pushed.git"),)
    )
    assert rp.configured_remotes(tmp_path / "not-a-repository", env) == rp.Remotes()


# --- Git itself ------------------------------------------------------------------------------------


def git(cwd: Path, *args: str, env: dict[str, str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=check)


@pytest.fixture
def lane_repo(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """A repository with a bare remote, on a branch with no upstream, configured as the spec warns:
    ``push.autoSetupRemote`` and ``push.default=current`` would publish it."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t"}
    env |= {"GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", str(remote), env=env)
    git(tmp_path, "init", "-q", "-b", "main", str(work), env=env)
    git(work, "commit", "-q", "--allow-empty", "-m", "init", env=env)
    git(work, "remote", "add", "origin", str(remote), env=env)
    git(work, "push", "-q", "origin", "main", env=env)
    git(work, "checkout", "-q", "-b", "boundroom/lane/S-1/a1", env=env)
    git(work, "commit", "-q", "--allow-empty", "-m", "lane", env=env)
    git(work, "config", "push.autoSetupRemote", "true", env=env)
    git(work, "config", "push.default", "current", env=env)
    return work, remote, env


def remote_branches(remote: Path, env: dict[str, str]) -> list[str]:
    return git(remote, "for-each-ref", "--format=%(refname)", "refs/heads", env=env).stdout.split()


PUSHES = {
    "no arguments, by push.autoSetupRemote and push.default=current": [],
    "to the remote by name": ["origin", "HEAD"],
    "to the remote by path": ["{remote}", "HEAD:refs/heads/x"],
    "to the remote by file URL": ["file://{remote}", "HEAD:refs/heads/x"],
    "with --set-upstream": ["--set-upstream", "origin", "HEAD"],
}


@pytest.mark.parametrize("name", PUSHES)
def test_a_lane_runner_s_git_push_fails_and_the_remote_is_untouched(lane_repo, name):
    work, remote, env = lane_repo
    args = [part.format(remote=remote) for part in PUSHES[name]]
    pushed = git(work, "push", *args, env=rp.lane_environment(env), check=False)
    assert pushed.returncode != 0, pushed.stdout + pushed.stderr
    assert remote_branches(remote, env) == ["refs/heads/main"]
    # The control: the same push, outside a lane, publishes the branch.
    assert git(work, "push", *args, env=env, check=False).returncode == 0
    assert remote_branches(remote, env) != ["refs/heads/main"]


def test_an_inherited_git_c_setting_does_not_reopen_the_push(lane_repo):
    work, remote, env = lane_repo
    inherited = env | {"GIT_CONFIG_PARAMETERS": "'push.default=current' 'push.autoSetupRemote=true'"}
    pushed = git(work, "push", env=rp.lane_environment(inherited), check=False)
    assert pushed.returncode != 0
    assert 'push.default is "nothing"' in pushed.stderr
    assert remote_branches(remote, env) == ["refs/heads/main"]


def test_a_lane_runner_can_still_commit_and_fetch(lane_repo):
    work, remote, env = lane_repo
    lane = rp.lane_environment(env)
    assert git(work, "commit", "-q", "--allow-empty", "-m", "more", env=lane, check=False).returncode == 0
    assert git(work, "fetch", "-q", "origin", env=lane, check=False).returncode == 0


def test_a_remote_s_own_push_url_is_replaced_and_fetch_and_clone_still_work(lane_repo, tmp_path):
    # pushInsteadOf doesn't apply to an explicit pushurl, so the lane clears and replaces each remote's.
    work, remote, env = lane_repo
    elsewhere = tmp_path / "pushed-elsewhere.git"
    git(tmp_path, "init", "-q", "--bare", str(elsewhere), env=env)
    git(work, "config", "remote.origin.pushurl", str(elsewhere), env=env)
    git(work, "config", "--add", "remote.origin.pushurl", str(remote), env=env)
    lane = rp.lane_environment(env, rp.configured_remotes(work, env))

    pushed = git(work, "push", "origin", "HEAD:refs/heads/x", env=lane, check=False)
    assert pushed.returncode != 0 and "/dev/null/boundroom-lane-no-push/origin" in pushed.stderr
    assert remote_branches(remote, env) == ["refs/heads/main"] and remote_branches(elsewhere, env) == []
    assert git(work, "fetch", "-q", "origin", env=lane, check=False).returncode == 0
    assert git(tmp_path, "clone", "-q", str(remote), str(tmp_path / "clone"), env=lane, check=False).returncode == 0
    assert git(work, "ls-remote", "origin", env=lane, check=False).returncode == 0
    # The control: without the lane's settings, the explicit push URLs take the push, which the catch-all rule misses.
    assert git(work, "push", "origin", "HEAD:refs/heads/x", env=rp.lane_environment(env), check=False).returncode == 0
    assert remote_branches(elsewhere, env) == ["refs/heads/x"]


def test_a_remote_named_with_an_equals_sign_is_closed_too(lane_repo, tmp_path):
    # The older 'key=value' form would split at the first "=", and set remote.a's push URL instead.
    work, _, env = lane_repo
    pushed = tmp_path / "pushed.git"
    git(tmp_path, "init", "-q", "--bare", str(pushed), env=env)
    git(work, "remote", "add", "a=b", str(tmp_path / "elsewhere.git"), env=env)
    git(work, "config", "remote.a=b.pushurl", str(pushed), env=env)
    lane = rp.lane_environment(env, rp.configured_remotes(work, env))
    assert git(work, "push", "a=b", "HEAD:refs/heads/x", env=lane, check=False).returncode != 0
    assert remote_branches(pushed, env) == []


def test_without_clearing_the_list_as_an_older_git_does_the_insteadof_rule_still_closes_a_push_url(lane_repo, tmp_path):
    # Older Git adds the empty pushurl entry instead of clearing the list, so the explicit push URL survives that
    # rule; leaving the clearing out here shows the insteadOf rule closes it on its own.
    work, remote, env = lane_repo
    elsewhere = tmp_path / "pushed-elsewhere.git"
    git(tmp_path, "init", "-q", "--bare", str(elsewhere), env=env)
    git(work, "config", "remote.origin.pushurl", str(elsewhere), env=env)
    found = rp.configured_remotes(work, env)
    lane = rp.lane_environment(env, rp.Remotes(urls=found.urls, push_urls=found.push_urls))
    assert git(work, "push", "origin", "HEAD:refs/heads/x", env=lane, check=False).returncode != 0
    assert remote_branches(elsewhere, env) == [] and remote_branches(remote, env) == ["refs/heads/main"]
    assert git(work, "fetch", "-q", "origin", env=lane, check=False).returncode == 0
