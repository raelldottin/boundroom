"""Keep the suite's git from starting background maintenance.

A git commit otherwise starts a detached `git maintenance run --auto`, which takes
.git/objects/maintenance.lock for a moment and fails the tests that check a command wrote nothing.
GIT_CONFIG_COUNT reaches every git a test starts with the inherited environment, and wins over
GIT_CONFIG_GLOBAL=/dev/null and every configuration file.

The same channels carry settings a caller injects: `git -c core.hooksPath=... push` hands them to
its pre-push hook in GIT_CONFIG_PARAMETERS, and a consumer's hook runs this suite. Every git a test
started would then run that consumer's hooks, so isolate() drops what was inherited first.
"""

from __future__ import annotations

import re
from collections.abc import MutableMapping

QUIET_GIT = (("maintenance.auto", "false"), ("gc.auto", "0"))


def quiet(environ: MutableMapping[str, str]) -> None:
    """Append QUIET_GIT to the GIT_CONFIG_COUNT settings in *environ*."""
    count = int(environ.get("GIT_CONFIG_COUNT") or 0)
    for offset, (key, value) in enumerate(QUIET_GIT):
        environ[f"GIT_CONFIG_KEY_{count + offset}"] = key
        environ[f"GIT_CONFIG_VALUE_{count + offset}"] = value
    environ["GIT_CONFIG_COUNT"] = str(count + len(QUIET_GIT))


INJECTED = re.compile(r"GIT_CONFIG_(PARAMETERS|COUNT|KEY_\d+|VALUE_\d+)")


def isolate(environ: MutableMapping[str, str]) -> None:
    """Drop the git settings *environ* inherited through -c or GIT_CONFIG_COUNT, then quiet()."""
    for name in [name for name in environ if INJECTED.fullmatch(name)]:
        del environ[name]
    quiet(environ)
