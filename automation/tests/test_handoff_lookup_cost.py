"""Finding a slice's latest handoff reads each handoff file once, whatever the queue's size.

``build_context.find_previous_handoff`` looks for the latest handoff of a slice's dependencies,
then of each earlier slice in the queue, until one has a handoff. It used to rescan the whole
handoff directory for every slice it tried, and to read every legacy handoff twice. On
Gymphant's queue (842 slices, 875 handoffs) one ``run_next --dry-run`` opened 4,499 handoff
files and validated 2,625 of them to try three slices; a slice preceded by many slices without a
handoff could cost slices x handoffs reads.

These tests pin the cost (each file opened at most once per lookup) and the result: the same
handoff the original scan chose, checked against a copy of that scan over generated directories.
"""

from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional

from automation.context import build_context as bc
from automation.supervisor import policy

# Paths opened while a test is counting. An audit hook can't be removed once added, so it is added
# once and records only while ``_COUNTING`` holds a directory.
_COUNTING: list[str] = []
_OPENED: list[str] = []


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if event == "open" and _COUNTING and isinstance(args[0], str) and args[0].startswith(_COUNTING[0]):
        _OPENED.append(args[0])


sys.addaudithook(_audit)


class count_opens:
    """Collect the files under *directory* opened inside the ``with`` block."""

    def __init__(self, directory: Path) -> None:
        self.directory = str(directory.resolve())
        self.opened: list[str] = []

    def __enter__(self) -> "count_opens":
        _OPENED.clear()
        _COUNTING.append(self.directory)
        return self

    def __exit__(self, *exc: object) -> None:
        _COUNTING.clear()
        self.opened = list(_OPENED)
        _OPENED.clear()


def original_latest_handoff_for_slice(handoff_dir: Path, slice_id: str) -> Optional[dict[str, Any]]:
    """The scan as it was before the index (v0.7.2), kept as the oracle for the result."""
    matches: list[tuple[str, dict[str, Any]]] = []
    for candidate in sorted(handoff_dir.glob("*.json")):
        try:
            payload = policy.load_handoff(candidate)
        except (ValueError, policy.ConfigError, OSError):
            payload = policy.load_legacy_handoff_for_context(candidate)
            if payload is None:
                continue
        if payload["slice_id"] != slice_id:
            continue
        matches.append((f"{payload.get('timestamp', '')}:{candidate.name}", payload))
    latest = max(matches, key=lambda match: match[0], default=None)
    return latest[1] if latest else None


def valid_handoff(slice_id: str, timestamp: str, summary: str = "did things") -> dict[str, Any]:
    return {
        "slice_id": slice_id,
        "status": "done",
        "summary": summary,
        "files_touched": [],
        "validations_passed": [],
        "validations_failed": [],
        "proof_level": "doc-only",
        "missing_proof_levels": [],
        "contract_status_changes": [],
        "residual_risks": ["none"],
        "recommended_next_slice": "",
        "recommended_next_reason": "",
        "repo_clean_status": "clean",
        "git_mirror_status": "not-checked",
        "dirty_paths_outside_scope": [],
        "timestamp": timestamp,
    }


def legacy_handoff(slice_id: str, timestamp: str, summary: str = "old format") -> dict[str, Any]:
    return {
        "slice_id": slice_id,
        "status": "done",
        "summary": summary,
        "files_touched": [],
        "validations_passed": [],
        "validations_failed": [],
        "recommended_next_slice": "",
        "recommended_next_reason": "",
        "timestamp": timestamp,
        "risks": [],
    }


def queue_record(slice_id: str, depends_on: Optional[list[str]] = None) -> dict[str, Any]:
    return {"slice_id": slice_id, "status": "done", "depends_on": depends_on or []}


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.handoffs = Path(temp_dir.name).resolve() / "handoffs"
        self.handoffs.mkdir()

    def write(self, name: str, content: Any) -> None:
        text = content if isinstance(content, str) else json.dumps(content)
        (self.handoffs / name).write_text(text, encoding="utf-8")


class TheHelpersMakeWhatTheySayTest(unittest.TestCase):
    def test_valid_handoff_passes_the_schema_and_legacy_handoff_does_not(self) -> None:
        self.assertEqual([], policy.validate_document(valid_handoff("a", "t"), policy.Handoff).errors)
        self.assertFalse(policy.validate_document(legacy_handoff("a", "t"), policy.Handoff).is_valid)


class TheResultIsTheOriginalScansTest(TempDirTestCase):
    SLICES = ["a", "b", "c", "a:b", "d"]
    TIMESTAMPS = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z", "2026-02-01", "", "9"]

    def random_document(self, rng: random.Random) -> Any:
        slice_id = rng.choice(self.SLICES)
        timestamp = rng.choice(self.TIMESTAMPS)
        kind = rng.choice(["valid", "valid", "legacy", "invalid", "no-slice", "list", "broken", "number-id", "residual"])
        summary = f"s{rng.randrange(10**6)}"
        if kind == "valid":
            return valid_handoff(slice_id, timestamp, summary)
        if kind == "legacy":
            return legacy_handoff(slice_id, timestamp, summary)
        if kind == "residual":
            document = legacy_handoff(slice_id, timestamp, summary)
            document["residual_risks"] = document.pop("risks")
            return document
        if kind == "invalid":
            return {"slice_id": slice_id, "timestamp": "2099-01-01T00:00:00Z", "summary": summary}
        if kind == "no-slice":
            document = valid_handoff(slice_id, timestamp, summary)
            del document["slice_id"]
            return document
        if kind == "number-id":
            return legacy_handoff(slice_id, timestamp, summary) | {"slice_id": 7}
        if kind == "list":
            return [valid_handoff(slice_id, timestamp, summary)]
        return "{oops"

    def test_every_slice_gets_the_handoff_the_original_scan_chose(self) -> None:
        for seed in range(60):
            for path in self.handoffs.iterdir():
                path.unlink()
            rng = random.Random(seed)
            names = {f"{rng.choice(['0', '1', 'a', 'b:', 'z'])}{rng.randrange(40)}" for _ in range(rng.randrange(1, 25))}
            for name in names:
                self.write(f"{name}.json", self.random_document(rng))
            # A file that isn't *.json is never a candidate.
            self.write("zz.txt", valid_handoff("a", "2999-01-01T00:00:00Z"))

            index = policy.HandoffIndex(self.handoffs)
            for slice_id in [*self.SLICES, "missing"]:
                with self.subTest(seed=seed, slice_id=slice_id):
                    expected = original_latest_handoff_for_slice(self.handoffs, slice_id)
                    self.assertEqual(expected, index.latest(slice_id))
                    self.assertEqual(expected, policy.latest_handoff_for_slice(self.handoffs, slice_id))

    def test_of_two_equal_keys_the_first_file_wins(self) -> None:
        # "t:a" + ":" + "b.json" and "t" + ":" + "a:b.json" make the same key; "a:b.json" sorts first.
        self.write("b.json", valid_handoff("a", "t:a", "second file"))
        self.write("a:b.json", valid_handoff("a", "t", "first file"))

        handoff = policy.HandoffIndex(self.handoffs).latest("a")

        self.assertEqual(original_latest_handoff_for_slice(self.handoffs, "a"), handoff)
        assert handoff is not None
        self.assertEqual("first file", handoff["summary"])

    def test_a_missing_directory_has_no_handoffs(self) -> None:
        self.assertIsNone(policy.HandoffIndex(self.handoffs / "missing").latest("a"))


class EachFileIsReadOnceTest(TempDirTestCase):
    def test_walking_back_through_slices_without_handoffs_opens_each_file_once(self) -> None:
        # Forty slices; only the first has a handoff, so the lookup for the last walks back through
        # 38 slices without one. Ten handoffs of other slices (legacy ones too) sit beside it.
        slices = [queue_record(f"s{i:02d}") for i in range(40)]
        self.write("0000-s00.json", valid_handoff("s00", "2026-01-01T00:00:00Z", "the one"))
        for i in range(10):
            maker = legacy_handoff if i % 2 else valid_handoff
            self.write(f"1{i:03d}-other.json", maker(f"other{i}", "2026-01-02T00:00:00Z"))
        files = sorted(path.as_posix() for path in self.handoffs.glob("*.json"))

        with count_opens(self.handoffs) as opens:
            handoff = bc.find_previous_handoff({"slices": slices}, slices[-1], self.handoffs)

        self.assertIsNotNone(handoff)
        assert handoff is not None
        self.assertEqual("the one", handoff["summary"])
        self.assertEqual(files, sorted(opens.opened), "each handoff file should be opened exactly once")

    def test_dependencies_and_earlier_slices_share_one_read(self) -> None:
        slices = [queue_record("a"), queue_record("b"), queue_record("c", depends_on=["x", "y"])]
        self.write("1-a.json", legacy_handoff("a", "2026-01-01T00:00:00Z", "a's"))
        self.write("2-z.json", valid_handoff("z", "2026-01-01T00:00:00Z"))

        with count_opens(self.handoffs) as opens:
            handoff = bc.find_previous_handoff({"slices": slices}, slices[-1], self.handoffs)

        assert handoff is not None
        self.assertEqual("a's", handoff["summary"])
        self.assertEqual(2, len(opens.opened), opens.opened)


class AnUnreadableHandoffIsSkippedTest(TempDirTestCase):
    def test_a_file_that_is_not_utf8_is_skipped_not_fatal(self) -> None:
        # The original scan raised UnicodeDecodeError here, so one such file stopped every run.
        (self.handoffs / "0-bad.json").write_bytes(b'{"slice_id": "a", "summary": "\xff"}')
        self.write("1-good.json", valid_handoff("a", "2026-01-01T00:00:00Z", "good"))

        handoff = policy.latest_handoff_for_slice(self.handoffs, "a")

        assert handoff is not None
        self.assertEqual("good", handoff["summary"])

    def test_a_number_too_long_to_parse_is_skipped_not_fatal(self) -> None:
        # Python refuses an integer of over 4,300 digits with ValueError; the original scan let it escape.
        self.write("0-long.json", '{"slice_id": "a", "n": ' + "9" * 5000 + "}")
        self.write("1-good.json", valid_handoff("a", "2026-01-01T00:00:00Z", "good"))

        handoff = policy.latest_handoff_for_slice(self.handoffs, "a")

        assert handoff is not None
        self.assertEqual("good", handoff["summary"])

    def test_a_directory_named_like_a_handoff_is_skipped(self) -> None:
        (self.handoffs / "0-dir.json").mkdir()
        self.write("1-good.json", valid_handoff("a", "2026-01-01T00:00:00Z", "good"))

        handoff = policy.latest_handoff_for_slice(self.handoffs, "a")

        assert handoff is not None
        self.assertEqual("good", handoff["summary"])


if __name__ == "__main__":
    unittest.main()
