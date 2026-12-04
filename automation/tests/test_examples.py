"""Boundroom's example files and the synced copies its tests read.

``automation/examples`` is a template entry in the reusable manifest: a consumer keeps its own
copy of each file, and a sync only adds the files it lacks. So the synced tests read Boundroom's
example queue and handoff from ``automation/tests/fixtures/examples``, which is synced as an
ordinary file and is the same in every consumer. Here, in Boundroom only, those copies must match
the examples, so an edit to one reaches the other. This file is never synced: in a consumer, the
two differ by design. ``test_boundroom_sync.py`` runs the synced tests in a consumer that keeps
older, customized examples.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = REPO_ROOT / "automation/examples"
FIXTURES = REPO_ROOT / "automation/tests/fixtures/examples"


class BoundroomExampleTests(unittest.TestCase):
    def manifest_entries(self) -> list[dict[str, object]]:
        return json.loads((REPO_ROOT / "automation/reusable-manifest.json").read_text(encoding="utf-8"))["entries"]

    def test_the_synced_fixtures_match_the_examples(self) -> None:
        fixtures = sorted(path.name for path in FIXTURES.iterdir() if path.is_file())
        self.assertEqual(["example-handoff.json", "example-slices.json"], fixtures)
        for name in fixtures:
            with self.subTest(fixture=name):
                self.assertEqual(
                    (EXAMPLES / name).read_bytes(),
                    (FIXTURES / name).read_bytes(),
                    f"copy automation/examples/{name} to automation/tests/fixtures/examples/{name}",
                )

    def test_the_fixtures_are_synced_as_ordinary_files(self) -> None:
        entries = {entry["source"]: entry for entry in self.manifest_entries()}
        for path in sorted(FIXTURES.iterdir()):
            source = path.relative_to(REPO_ROOT).as_posix()
            with self.subTest(fixture=source):
                self.assertIn(source, entries)
                self.assertIs(False, entries[source]["template"], "a template keeps the consumer's copy")
                self.assertNotIn("component", entries[source], "the core's synced tests read it")

    def test_this_file_is_not_synced(self) -> None:
        here = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
        for entry in self.manifest_entries():
            source = str(entry["source"])
            with self.subTest(source=source):
                self.assertFalse(
                    here == source or here.startswith(source.rstrip("/") + "/"),
                    "a consumer keeps its own examples, so this comparison can't hold there",
                )


if __name__ == "__main__":
    unittest.main()
