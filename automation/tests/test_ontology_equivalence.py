"""Each caller of a control-plane relation against the resolver, over generated inputs (SPEC-015 RA-ONT-002).

Before a caller moves onto the resolver, the old function and the resolver must give the same answer
for every input. This module keeps a verbatim copy of each old function as it was on ``main`` at
175612a (the ``legacy_*`` functions), so the check still runs after the switch: the live function,
its legacy copy and the resolver must agree three ways.

Inputs are hand-picked edge cases (``.``, ``..``, doubled and trailing slashes, ``**`` and ``*``
suffixes, empty lists, ``.`` meaning everything, absolute paths, whitespace components, and case
variants including ``ß``, ``ẞ``, ``ﬁ``, ``ς`` and ``İ``, whose ``lower`` and ``casefold`` differ or
agree) and seeded random combinations of them. Standard library only.

Four callers gave different answers on some inputs, and the owner chose the resolver's (#349). They are
pinned the same way: the live caller agrees with the resolver everywhere, its legacy copy everywhere
except on a stated class of inputs, and a witness input shows both answers.
``docs/architecture/information-hierarchy.md`` lists each one.
"""

from __future__ import annotations

import posixpath
import random
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from typing import Any, Collection, Iterator, Optional, Sequence

from automation.ontology import resolver
from automation.schemas import models
from automation.supervisor import lane_admission, lane_plan, policy, runner_profile

SEED = 20261201
RANDOM_CASES = 3000

# --- Legacy copies: the code as it was on main at 175612a, verbatim apart from names ----------------


def legacy_normalize_repo_path(path: str) -> str:
    return PurePosixPath(path.strip()).as_posix()


def legacy_path_matches_prefix(path: str, prefix: str) -> bool:
    normalized_path = legacy_normalize_repo_path(path)
    normalized_prefix = legacy_normalize_repo_path(prefix)
    if normalized_prefix == ".":
        return True
    return normalized_path == normalized_prefix or normalized_path.startswith(f"{normalized_prefix}/")


def legacy_out_of_scope_paths(
    dirty_paths: list[str], allowed_paths: list[str], supervisor_owned_paths: list[str], handoff: Optional[str] = None
) -> list[str]:
    own_handoff = legacy_normalize_repo_path(handoff) if handoff else None
    unexpected: list[str] = []
    for path in dirty_paths:
        if legacy_normalize_repo_path(path) == own_handoff:
            continue
        if any(legacy_path_matches_prefix(path, prefix) for prefix in supervisor_owned_paths):
            continue
        if any(legacy_path_matches_prefix(path, prefix) for prefix in allowed_paths):
            continue
        unexpected.append(path)
    return sorted(set(unexpected))


def legacy_owned_entry_prefix(entry: str) -> str:  # automation.schemas.models.owned_entry_prefix
    prefix = PurePosixPath(entry.strip()).as_posix()
    while prefix.endswith(("/**", "/*")):
        prefix = prefix[: prefix.rindex("/")]
    return PurePosixPath(prefix.strip()).as_posix() if prefix not in ("", "*", "**") else "."


def legacy_resolved_repo_path(path: str) -> str:
    normalized = legacy_normalize_repo_path(path)
    return posixpath.normpath(normalized) if normalized else normalized


def legacy_under_owned(path: str, owned_prefixes: Collection[str]) -> bool:
    folded = path.casefold()
    return any(prefix == "." or folded == prefix or folded.startswith(f"{prefix}/") for prefix in owned_prefixes)


def legacy_scope_violations(
    changed_paths: Collection[str],
    allowed_paths: Collection[str],
    supervisor_owned_paths: Collection[str],
    handoff: Optional[str],
    supervisor_writes: Collection[str] = (),
) -> list[str]:
    own_handoff = legacy_normalize_repo_path(handoff) if handoff else None
    written = {legacy_normalize_repo_path(path).casefold() for path in supervisor_writes}
    owned = [legacy_owned_entry_prefix(entry).casefold() for entry in supervisor_owned_paths]
    violations: set[str] = set()
    for path in changed_paths:
        normalized = legacy_normalize_repo_path(path)
        if normalized == own_handoff:
            continue
        resolved = legacy_resolved_repo_path(normalized)
        if legacy_under_owned(resolved, owned) or resolved != normalized and legacy_under_owned(normalized, owned):
            if normalized.casefold() not in written:
                violations.add(normalized)
            continue
        outside = resolved == ".." or resolved.startswith(("../", "/"))
        if outside or not any(legacy_path_matches_prefix(resolved, prefix) for prefix in allowed_paths):
            violations.add(normalized)
    return sorted(violations)


def legacy_owned_digest_selects(path: str, supervisor_owned_paths: Collection[str]) -> bool:
    """Whether ``policy.owned_digests`` hashes *path*: the pure part of its loop."""
    owned = [legacy_owned_entry_prefix(entry).casefold() for entry in supervisor_owned_paths]
    normalized = legacy_normalize_repo_path(path)
    return legacy_under_owned(legacy_resolved_repo_path(normalized), owned)


def legacy_paths_overlap(first: Sequence[str], second: Sequence[str]) -> bool:
    if not first or not second:
        return True
    folded_first, folded_second = [one.casefold() for one in first], [other.casefold() for other in second]
    return any(
        legacy_path_matches_prefix(one, other) or legacy_path_matches_prefix(other, one)
        for one in folded_first
        for other in folded_second
    )


def legacy_inside_parent(path: str, parent_paths: Sequence[str]) -> bool:
    """``lane_plan.check_plan``'s test that a child's allowed path is inside the slice's."""
    return any(legacy_path_matches_prefix(path, prefix) for prefix in parent_paths)


def legacy_lane_plan_overlaps(first: str, second: str) -> bool:
    return legacy_path_matches_prefix(first, second) or legacy_path_matches_prefix(second, first)


def legacy_owned_overlap(path: str, supervisor_owned_paths: Sequence[str]) -> Optional[str]:
    folded = path.lower()
    for entry in supervisor_owned_paths:
        if legacy_lane_plan_overlaps(folded, legacy_owned_entry_prefix(entry).lower()):
            return entry
    return None


def legacy_runner_owned_prefix(entry: str) -> str:
    prefix = PurePosixPath(entry.strip()).as_posix()
    while prefix.endswith("/**"):
        prefix = prefix[:-3]
    prefix = prefix.rstrip("/")
    return PurePosixPath(prefix).as_posix() if prefix else "."


def legacy_covers(prefix: str, path: str) -> bool:
    return prefix == "." or path == prefix or path.startswith(f"{prefix}/")


LEGACY_PROOF_LEVELS: tuple[str, ...] = (
    "doc-only",
    "domain-tested",
    "build-tested",
    "running-app-smoke",
    "flow-verified",
    "screenshot-verified",
    "device-verified",
    "testflight-verified",
)
LEGACY_PROOF_LADDER = {level: rank for rank, level in enumerate(LEGACY_PROOF_LEVELS)}


def legacy_meets_proof_level(achieved: str, required: str) -> bool:
    if not required:
        return True
    if not achieved or achieved not in LEGACY_PROOF_LADDER:
        return False
    return LEGACY_PROOF_LADDER[achieved] >= LEGACY_PROOF_LADDER.get(required, 0)


def legacy_find_slice(queue_data: dict[str, Any], slice_id: str) -> Optional[dict[str, Any]]:
    for slice_record in queue_data["slices"]:
        if slice_record["slice_id"] == slice_id:
            return slice_record
    return None


def legacy_dependencies_satisfied(slice_record: dict[str, Any], queue_data: dict[str, Any]) -> bool:
    for dependency in slice_record["depends_on"]:
        dependency_record = legacy_find_slice(queue_data, dependency)
        if dependency_record is None or dependency_record["status"] != "done":
            return False
    return True


def legacy_waiting_on(record: dict[str, Any], queue_data: dict[str, Any]) -> list[str]:
    """``operator_status``'s ``waiting_on`` list for a queued slice whose dependencies aren't satisfied."""
    return [
        dependency
        for dependency in record["depends_on"]
        if (legacy_find_slice(queue_data, dependency) or {}).get("status") != "done"
    ]


# --- Inputs ---------------------------------------------------------------------------------------

ATOMS = (
    "a",
    "A",
    "b",
    "docs",
    "Docs",
    "DOCS",
    "automation",
    "Automation",
    "queue",
    "QUEUE",
    "x.py",
    "ß",
    "ẞ",
    "ss",
    "SS",
    "Straße",
    "strasse",
    "STRASSE",
    "İ",
    "i̇",
    "i",
    "I",
    "ﬁ",
    "fi",
    "FI",
    "σ",
    "ς",
    "Σ",
    ".",
    "..",
    "*",
    "**",
    " ",
    "",
)
LEADS = ("", "", "", "", "./", "/", "//", " ", "../", "./../")
SEPARATORS = ("/", "/", "/", "//", "/./", "/../")
TRAILS = ("", "", "", "", "/", "/**", "/*", " ", "//", "/.")
HAND_PATHS = (
    "",
    " ",
    ".",
    "./",
    "..",
    "../x",
    "/abs",
    "//abs",
    "///abs",
    "a",
    "a/",
    "a//b/",
    "a/./b",
    "a/../b",
    "docs/../automation/queue/x",
    "automation/queue/../../src/x",
    "automation/queue/slices.json",
    "automation/queue/slices.json.bak",
    "Automation/Queue/x",
    "x/ /",
    "a/ / /",
    " a/b ",
    "docs\\y",
    "a/**",
    "a/*",
    "a/**/b",
    "**",
    "*",
    "Straße/x",
    "STRASSE/x",
    "strasse/x",
    "ẞ/x",
    "ss/x",
    "İ/x",
    "i̇/x",
    "ﬁle",
    "FILE",
    "ς/x",
    "σ/x",
)
OWNED_ENTRIES = (
    "automation/queue/slices.json",
    "automation/handoffs/",
    "automation/handoffs/*",
    "Automation/Queue",
    "a/**",
    "a/*",
    "a/**/*",
    "**",
    "*",
    "",
    "/",
    "Straße/",
    "ﬁ/",
    "./docs/",
    " docs/** ",
    "x/ /**",
)
STATUSES = ("queued", "in_progress", "blocked", "deferred", "done", "failed")
SLICE_IDS = ("A", "B", "C", "D", "E", "F")


def random_path(rng: random.Random) -> str:
    if rng.random() < 0.25:
        return rng.choice(HAND_PATHS)
    parts = [rng.choice(ATOMS) for _ in range(rng.randint(0, 4))]
    text = ""
    for index, part in enumerate(parts):
        text += (rng.choice(SEPARATORS) if index else "") + part
    return rng.choice(LEADS) + text + rng.choice(TRAILS)


def random_paths(rng: random.Random, most: int = 3) -> list[str]:
    return [random_path(rng) for _ in range(rng.randint(0, most))]


def random_owned(rng: random.Random) -> list[str]:
    return [rng.choice(OWNED_ENTRIES) if rng.random() < 0.6 else random_path(rng) for _ in range(rng.randint(0, 3))]


def path_pairs() -> Iterator[tuple[str, str]]:
    for one in HAND_PATHS:
        for other in HAND_PATHS:
            yield one, other
    rng = random.Random(SEED)
    for _ in range(RANDOM_CASES):
        yield random_path(rng), random_path(rng)


def random_queue(rng: random.Random) -> dict[str, Any]:
    slices = []
    for _ in range(rng.randint(0, 6)):
        candidates = (*SLICE_IDS, "missing")
        slices.append(
            {
                "slice_id": rng.choice(SLICE_IDS),
                "status": rng.choice(STATUSES),
                "depends_on": [rng.choice(candidates) for _ in range(rng.randint(0, 3))],
            }
        )
    return {"slices": slices}


def has_case_trap(*texts: str) -> bool:
    """Whether any text holds a character whose ``lower`` and ``casefold`` differ (ß, ẞ, ﬁ, ς ...)."""
    return any(text.lower() != text.casefold() for text in texts)


# --- The resolver's form of each caller -----------------------------------------------------------


def resolver_out_of_scope_paths(
    dirty: list[str], allowed: list[str], owned: list[str], handoff: Optional[str] = None
) -> list[str]:
    own = resolver.normalize(handoff) if handoff else None
    return sorted(
        {
            p
            for p in dirty
            if resolver.normalize(p) != own and not resolver.in_allowed(owned, p) and not resolver.in_allowed(allowed, p)
        }
    )


def resolver_scope_violations(
    changed: Collection[str],
    allowed: Collection[str],
    owned: Collection[str],
    handoff: Optional[str],
    writes: Collection[str] = (),
) -> list[str]:
    own = resolver.normalize(handoff) if handoff else None
    written = {resolver.normalize(path).casefold() for path in writes}
    violations: set[str] = set()
    for path in changed:
        normalized = resolver.normalize(path)
        if normalized == own:
            continue
        if resolver.in_owned(owned, path):
            if normalized.casefold() not in written:
                violations.add(normalized)
            continue
        resolved = posixpath.normpath(resolver.normalize(normalized))
        if resolved == ".." or resolved.startswith(("../", "/")) or not resolver.in_allowed(allowed, resolved):
            violations.add(normalized)
    return sorted(violations)


class Equivalence(unittest.TestCase):
    maxDiff = 2000

    def assertAgree(self, cases: Iterator[tuple[Any, ...]], *functions: Any) -> int:
        """Every function gives the same answer for every case; returns how many cases ran."""
        count = 0
        for case in cases:
            answers = [function(*case) for function in functions]
            if any(answer != answers[0] for answer in answers[1:]):
                self.fail(f"{case!r}: {answers!r}")
            count += 1
        return count


# --- Switched callers: live == legacy == resolver -------------------------------------------------


class AllowedPathEquivalenceTest(Equivalence):
    def test_normalize_repo_path_is_the_resolvers_normalize(self) -> None:
        paths = ((path,) for pair in path_pairs() for path in pair)
        self.assertAgree(paths, legacy_normalize_repo_path, policy.normalize_repo_path, resolver.normalize)

    def test_path_matches_prefix_is_in_allowed_with_one_prefix(self) -> None:
        def via_resolver(path: str, prefix: str) -> bool:
            return resolver.in_allowed([prefix], path)

        ran = self.assertAgree(path_pairs(), legacy_path_matches_prefix, policy.path_matches_prefix, via_resolver)
        self.assertGreater(ran, RANDOM_CASES)

    def test_a_childs_path_is_inside_the_slices_as_in_allowed_says(self) -> None:
        rng = random.Random(SEED + 1)
        cases = ((random_path(rng), random_paths(rng)) for _ in range(RANDOM_CASES))

        def via_resolver(path: str, parent: list[str]) -> bool:
            return resolver.in_allowed(parent, path)

        self.assertAgree(cases, legacy_inside_parent, via_resolver)

    def test_out_of_scope_paths_reads_owned_and_allowed_entries_as_allowed_paths(self) -> None:
        rng = random.Random(SEED + 2)

        def cases() -> Iterator[tuple[list[str], list[str], list[str], Optional[str]]]:
            for _ in range(RANDOM_CASES):
                dirty = random_paths(rng, 5)
                handoff = rng.choice((None, "", random_path(rng), *(dirty[:1] or [None])))
                yield dirty, random_paths(rng), random_owned(rng), handoff

        self.assertAgree(cases(), legacy_out_of_scope_paths, policy.out_of_scope_paths, resolver_out_of_scope_paths)


class OwnedPathEquivalenceTest(Equivalence):
    def test_owned_entry_prefix_is_the_resolvers_owned_prefix(self) -> None:
        entries = ((entry,) for entry in (*OWNED_ENTRIES, *(p for pair in path_pairs() for p in pair)))
        self.assertAgree(
            entries, legacy_owned_entry_prefix, models.owned_entry_prefix, policy.owned_entry_prefix, resolver.owned_prefix
        )

    def test_scope_violations_reads_ownership_as_in_owned_and_scope_as_in_allowed(self) -> None:
        rng = random.Random(SEED + 3)

        def cases() -> Iterator[tuple[list[str], list[str], list[str], Optional[str], list[str]]]:
            for _ in range(RANDOM_CASES):
                changed = random_paths(rng, 5)
                handoff = rng.choice((None, "", random_path(rng), *(changed[:1] or [None])))
                writes = [rng.choice((p, p.upper(), "./" + p)) for p in changed if rng.random() < 0.3]
                yield changed, random_paths(rng), random_owned(rng), handoff, writes

        self.assertAgree(cases(), legacy_scope_violations, policy.scope_violations, resolver_scope_violations)

    def test_in_owned_is_the_scope_gates_ownership_test(self) -> None:
        rng = random.Random(SEED + 4)
        cases = [
            (rng.choice(HAND_PATHS) if rng.random() < 0.3 else random_path(rng), random_owned(rng)) for _ in range(RANDOM_CASES)
        ]

        def legacy(path: str, owned: list[str]) -> bool:
            return legacy_scope_violations([path], ["."], owned, None) != [] and not legacy_outside(path)

        def via_resolver(path: str, owned: list[str]) -> bool:
            return resolver.in_owned(owned, path) and not legacy_outside(path)

        self.assertAgree(iter(cases), legacy, via_resolver)


def legacy_outside(path: str) -> bool:
    resolved = legacy_resolved_repo_path(legacy_normalize_repo_path(path))
    return resolved == ".." or resolved.startswith(("../", "/"))


class OverlapEquivalenceTest(Equivalence):
    def test_paths_overlap_is_the_resolvers_overlaps(self) -> None:
        rng = random.Random(SEED + 5)
        cases = [(random_paths(rng), random_paths(rng)) for _ in range(RANDOM_CASES)]
        cases += [([one], [other]) for one, other in path_pairs()]
        self.assertAgree(iter(cases), legacy_paths_overlap, lane_admission.paths_overlap, resolver.overlaps)


class ProofLadderEquivalenceTest(Equivalence):
    LEVELS = (*LEGACY_PROOF_LEVELS, "", "bogus", "DOC-ONLY", "doc-only ", "build_tested")

    def test_meets_proof_level_is_the_resolvers_meets(self) -> None:
        cases = ((achieved, required) for achieved in self.LEVELS for required in self.LEVELS)
        self.assertAgree(cases, legacy_meets_proof_level, policy.meets_proof_level, resolver.meets)

    def test_an_empty_value_of_another_type_is_judged_as_before(self) -> None:
        for achieved in (None, [], {}):
            with self.subTest(achieved=achieved):
                self.assertIs(legacy_meets_proof_level(achieved, "doc-only"), resolver.meets(achieved, "doc-only"))  # ty: ignore[invalid-argument-type]

    def test_the_ladders_are_one(self) -> None:
        self.assertEqual(LEGACY_PROOF_LADDER, policy.PROOF_LADDER)
        self.assertEqual(LEGACY_PROOF_LADDER, resolver.PROOF_LADDER)


class DependencyEquivalenceTest(Equivalence):
    def queues(self) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
        rng = random.Random(SEED + 6)
        for _ in range(RANDOM_CASES):
            queue = random_queue(rng)
            for record in queue["slices"]:
                yield record, queue
            outsider = {"slice_id": "Z", "status": "queued", "depends_on": [rng.choice(SLICE_IDS) for _ in range(2)]}
            yield outsider, queue  # a record the queue doesn't hold is judged on its own dependencies

    def test_dependencies_satisfied_is_waiting_on_nothing(self) -> None:
        def via_resolver(record: dict[str, Any], queue: dict[str, Any]) -> bool:
            return not resolver.waiting_on(queue, record["depends_on"])

        self.assertAgree(self.queues(), legacy_dependencies_satisfied, policy.dependencies_satisfied, via_resolver)

    def test_operator_status_waiting_on_is_the_resolvers(self) -> None:
        def via_resolver(record: dict[str, Any], queue: dict[str, Any]) -> list[str]:
            return list(resolver.waiting_on(queue, record["depends_on"]))

        # The live code is inline in operator_status.collect; test_operator_status.py covers it there.
        self.assertAgree(self.queues(), legacy_waiting_on, via_resolver)

    def test_blocked_by_is_waiting_on_for_the_queues_own_record(self) -> None:
        rng = random.Random(SEED + 7)
        for _ in range(RANDOM_CASES):
            queue = random_queue(rng)
            for slice_id in (*SLICE_IDS, "missing"):
                record = legacy_find_slice(queue, slice_id)
                expected = tuple(legacy_waiting_on(record, queue)) if record is not None else ()
                self.assertEqual(expected, resolver.blocked_by(queue, slice_id), (queue, slice_id))


# --- Callers changed to the resolver: live == resolver, and the legacy copy differed only as named ---


class ChangedCallerTest(Equivalence):
    """Callers whose answers changed when they moved onto the resolver (the owner's decision on #349).

    Each live caller agrees with the resolver on every input. Its legacy copy agrees too, except on a
    stated class of inputs, and a witness shows the old answer and the new one.
    """

    def sweep(self, cases: Iterator[tuple[Any, ...]], old: Any, new: Any, differs: Any) -> int:
        """*old* and *new* agree on every case *differs* doesn't flag; returns how many cases differed."""
        differed = 0
        for case in cases:
            if old(*case) != new(*case):
                differed += 1
                self.assertTrue(differs(*case), f"an unlisted difference: {case!r}: {old(*case)!r} != {new(*case)!r}")
        return differed

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.empty = Path(directory.name) / "repo"
        self.empty.mkdir()

    def test_lane_plans_owned_overlap_folds_case_as_the_scope_gate_does(self) -> None:
        def live(path: str, owned: list[str]) -> bool:
            return lane_plan._owned_overlap(path, owned) is not None

        def new(path: str, owned: list[str]) -> bool:
            return any(resolver.overlaps([path], [resolver.owned_prefix(entry)]) for entry in owned)

        def old(path: str, owned: list[str]) -> bool:
            return legacy_owned_overlap(path, owned) is not None

        def differs(path: str, owned: list[str]) -> bool:
            return has_case_trap(path, *owned)  # lower() and casefold() differ: ß, ẞ, ﬁ, ς

        rng = random.Random(SEED + 8)
        cases = [(random_path(rng), random_owned(rng)) for _ in range(RANDOM_CASES)]
        self.assertAgree(iter(cases), live, new)
        self.assertGreater(self.sweep(iter(cases), old, new, differs), 0)
        self.assertEqual(
            (None, "Straße/"),
            (legacy_owned_overlap("strasse/x", ["Straße/"]), lane_plan._owned_overlap("strasse/x", ["Straße/"])),
        )
        self.assertEqual((None, "ﬁle"), (legacy_owned_overlap("file", ["ﬁle"]), lane_plan._owned_overlap("file", ["ﬁle"])))

    def test_owned_digests_takes_a_path_the_scope_gate_calls_owned_by_either_spelling(self) -> None:
        def live(path: str, owned: list[str]) -> bool:
            return policy.normalize_repo_path(path) in policy.owned_digests(self.empty, [path], owned)

        def new(path: str, owned: list[str]) -> bool:
            return resolver.in_owned(owned, path)

        def differs(path: str, owned: list[str]) -> bool:
            # Only the spelled path is owned: the legacy copy looked at the resolved path alone.
            spelled = legacy_normalize_repo_path(path)
            return legacy_under_owned(spelled, [legacy_owned_entry_prefix(entry).casefold() for entry in owned])

        rng = random.Random(SEED + 9)
        cases = [(random_path(rng), random_owned(rng)) for _ in range(RANDOM_CASES)]
        cases += [(path, list(OWNED_ENTRIES[:2])) for path in HAND_PATHS]
        self.assertAgree(iter(cases), live, new)
        self.assertGreater(self.sweep(iter(cases), legacy_owned_digest_selects, new, differs), 0)
        owned = ["automation/queue"]
        witness = "automation/queue/../../src/x"
        self.assertEqual((False, True), (legacy_owned_digest_selects(witness, owned), live(witness, owned)))

    def test_the_runner_profile_spares_the_handoff_under_the_prefix_the_scope_gate_owns(self) -> None:
        def live(entry: str, handoff: str) -> bool:
            # In an empty repository a spared entry walks no files, so it leaves no deny rule.
            return runner_profile._owned_denies([entry], handoff, self.empty) == []

        def new(entry: str, handoff: str) -> bool:
            prefix, target = resolver.owned_prefix(entry), posixpath.normpath(resolver.normalize(handoff))
            outside = posixpath.isabs(prefix) or posixpath.normpath(prefix).split("/")[0] == ".."
            return bool(handoff) and not outside and resolver.in_allowed([prefix], target)

        def old(entry: str, handoff: str) -> bool:
            return bool(handoff) and legacy_covers(legacy_runner_owned_prefix(entry), handoff)

        def differs(entry: str, handoff: str) -> bool:
            # The legacy copy kept a single-star glob, read "/" as everything, kept whitespace
            # components, and took the handoff as spelled; the resolver does none of these.
            normal = legacy_normalize_repo_path(entry)
            glob = "*" in normal or normal in ("/", "//") or any(part.strip() != part for part in normal.split("/"))
            outside = posixpath.isabs(normal) or posixpath.normpath(normal).split("/")[0] == ".."
            return glob or outside or posixpath.normpath(legacy_normalize_repo_path(handoff)) != handoff

        rng = random.Random(SEED + 10)
        cases = [
            (rng.choice(OWNED_ENTRIES) if rng.random() < 0.5 else random_path(rng), random_path(rng)) for _ in range(RANDOM_CASES)
        ]
        cases += [(entry, handoff) for entry in OWNED_ENTRIES for handoff in HAND_PATHS]
        self.assertAgree(iter(cases), live, new)
        self.assertGreater(self.sweep(iter(cases), old, new, differs), 0)
        witnesses = {
            ("automation/handoffs/*", "automation/handoffs/h.json"): (False, True),
            ("automation/handoffs", "./automation/handoffs/h.json"): (False, True),
            ("automation/handoffs", "docs/../automation/handoffs/h.json"): (False, True),
            ("a/**/*", "a/b/h.json"): (False, True),
        }
        for (entry, handoff), answers in witnesses.items():
            with self.subTest(entry=entry, handoff=handoff):
                self.assertEqual(answers, (old(entry, handoff), live(entry, handoff)))

    def test_normalize_is_not_idempotent_on_whitespace_components(self) -> None:
        # Not a difference between a caller and the resolver, but why in_owned normalizes twice.
        self.assertEqual("a/ ", resolver.normalize("a/ /"))
        self.assertEqual("a", resolver.normalize(resolver.normalize("a/ /")))


if __name__ == "__main__":
    unittest.main()
