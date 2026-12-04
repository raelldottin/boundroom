"""What a sync vendors must pass the checks a consumer runs on it.

Boundroom's own gate type-checks with ty, but Owlory type-checks its vendored ``automation/``
with pyright in basic mode, and pyright rejects some code ty accepts. v0.7.1 shipped two files
that failed Owlory's check (``demo_reject.py`` and ``test_benchmark_jspace.py``), which held its
sync. This module runs the pinned pyright over every Python file the sync manifest vendors, with
the strictest consumer configuration known, and fails on any error or warning.

It also pins down the test dependencies the synced tests skip without: Boundroom's own gate
must have them, so those skips never hide a test here.

This file is not synced: it checks Boundroom's release, not a consumer's copy.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST = REPO_ROOT / "automation/reusable-manifest.json"

# Owlory's pyrightconfig.json excludes the vendored benchmark package, but not its tests.
CONSUMER_EXCLUDED_PREFIXES = ("automation/benchmark/",)

# Owlory's pyrightconfig.json (2026-12-04), the strictest consumer configuration known. Its
# include and exclude are replaced by the vendored file list below.
CONSUMER_PYRIGHT_SETTINGS = {
    "typeCheckingMode": "basic",
    "reportMissingImports": "error",
    "reportMissingTypeStubs": "none",
    "reportPossiblyUnboundVariable": "error",
    "reportUndefinedVariable": "error",
    "reportArgumentType": "error",
    "reportOptionalSubscript": "error",
    "reportAssignmentType": "error",
}


def vendored_python_files() -> list[str]:
    """Every Python file the sync manifest places in a consumer that a consumer type-checks."""
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    files: set[str] = set()
    for entry in manifest["entries"]:
        source = entry["source"]
        if entry["kind"] == "file":
            candidates = [source]
        elif entry["kind"] == "directory":
            candidates = [
                path.relative_to(REPO_ROOT).as_posix()
                for path in (REPO_ROOT / source).rglob("*.py")
                if "__pycache__" not in path.parts
            ]
        else:
            raise AssertionError(f"unknown manifest entry kind {entry['kind']!r} for {source}")
        files.update(path for path in candidates if path.endswith(".py") and not path.startswith(CONSUMER_EXCLUDED_PREFIXES))
    return sorted(files)


def run_consumer_pyright(files: list[str]) -> dict:
    """Run the pinned pyright over ``files`` the way a consumer does, and return its JSON report."""
    with tempfile.TemporaryDirectory() as raw:
        config = Path(raw) / "pyrightconfig.json"
        config.write_text(
            json.dumps(
                {
                    **CONSUMER_PYRIGHT_SETTINGS,
                    "extraPaths": [str(REPO_ROOT)],
                    "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}",
                }
            ),
            encoding="utf-8",
        )
        # Files named on the command line replace the config's include; its settings still apply.
        # --outputjson also turns off the wrapper's check for a newer pyright on PyPI.
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "pyright",
                "--outputjson",
                "--project",
                str(config),
                "--pythonpath",
                sys.executable,
                *(str(REPO_ROOT / path) for path in files),
            ],
            cwd=raw,
            capture_output=True,
            text=True,
            timeout=600,
            env={**os.environ, "PYRIGHT_PYTHON_IGNORE_WARNINGS": "1"},
        )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"pyright did not report JSON (exit {completed.returncode}):\n{completed.stdout}\n{completed.stderr}"
        ) from error


class VendoredFilesPassConsumerPyrightTests(unittest.TestCase):
    def test_the_vendored_file_list_covers_the_synced_code_and_tests(self) -> None:
        files = vendored_python_files()

        for expected in (
            "automation/supervisor/run_next.py",
            "automation/examples/demo_reject.py",
            "automation/tests/test_harness.py",
            "automation/tests/test_benchmark_jspace.py",
            "automation/tests/test_benchmark_trackr.py",
        ):
            self.assertIn(expected, files)
        self.assertFalse([path for path in files if path.startswith("automation/benchmark/")])
        # Not vendored, so not a consumer's to check.
        self.assertNotIn("automation/tests/test_consumer_portability.py", files)

    def test_every_vendored_python_file_passes_pyright_as_a_consumer_runs_it(self) -> None:
        files = vendored_python_files()

        report = run_consumer_pyright(files)

        # A run that analyzed nothing would pass vacuously.
        self.assertEqual(len(files), report["summary"]["filesAnalyzed"], report["summary"])
        problems = [
            f"{Path(item['file']).relative_to(REPO_ROOT).as_posix()}:{item['range']['start']['line'] + 1}:"
            f"{item['range']['start']['character'] + 1} {item['severity']} {item.get('rule', '')}: {item['message']}"
            for item in report["generalDiagnostics"]
            if item["severity"] in ("error", "warning")
        ]
        self.assertEqual([], problems, "\n".join(problems))


class BoundroomGateHasTheSyncedTestsOptionalDependenciesTests(unittest.TestCase):
    """The synced tests skip without these; Boundroom's gate must never skip them."""

    def test_pytest_is_installed(self) -> None:
        self.assertIsNotNone(importlib.util.find_spec("pytest"))

    def test_the_telemetry_extra_is_installed(self) -> None:
        # boundroom[telemetry]: telemetry.configure imports logfire and the opentelemetry SDK.
        self.assertIsNotNone(importlib.util.find_spec("logfire"))
        self.assertIsNotNone(importlib.util.find_spec("opentelemetry"))
        self.assertIsNotNone(importlib.util.find_spec("opentelemetry.sdk"))


if __name__ == "__main__":
    unittest.main()
