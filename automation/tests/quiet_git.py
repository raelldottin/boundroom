"""Keep the suite's git from starting background maintenance.

A git commit otherwise starts a detached `git maintenance run --auto`, which takes
.git/objects/maintenance.lock for a moment and fails the tests that check a command wrote nothing.
GIT_CONFIG_COUNT reaches every git a test starts with the inherited environment, and wins over
GIT_CONFIG_GLOBAL=/dev/null and every configuration file.
"""

from __future__ import annotations

from collections.abc import MutableMapping

QUIET_GIT = (("maintenance.auto", "false"), ("gc.auto", "0"))


def quiet(environ: MutableMapping[str, str]) -> None:
    """Append QUIET_GIT to the GIT_CONFIG_COUNT settings in *environ*."""
    count = int(environ.get("GIT_CONFIG_COUNT") or 0)
    for offset, (key, value) in enumerate(QUIET_GIT):
        environ[f"GIT_CONFIG_KEY_{count + offset}"] = key
        environ[f"GIT_CONFIG_VALUE_{count + offset}"] = value
    environ["GIT_CONFIG_COUNT"] = str(count + len(QUIET_GIT))
