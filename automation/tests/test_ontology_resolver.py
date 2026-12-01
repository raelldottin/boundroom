"""The control-plane resolver (SPEC-015 RA-ONT-002): what each relation answers, case by case.

Every function is pure, so each case states its inputs and the whole answer. The equivalence of
each relation with the supervisor code it replaces is in ``test_ontology_equivalence.py``.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import Any

from automation.ontology import ladder, resolver

ONTOLOGY = Path(resolver.__file__).resolve().parent


def queue(*records: tuple[str, str, list[str]]) -> dict[str, Any]:
    """A queue of (slice_id, status, depends_on) records, in queue order."""
    return {"slices": [{"slice_id": sid, "status": status, "depends_on": deps} for sid, status, deps in records]}


class NormalizeTest(unittest.TestCase):
    def test_a_path_is_stripped_and_put_in_posix_normal_form_without_resolving_dot_dot(self) -> None:
        cases = (
            ("./x", "x"),
            ("docs/", "docs"),
            ("", "."),
            ("   ", "."),
            ("a//b", "a/b"),
            ("a/./b", "a/b"),
            ("a/../b", "a/../b"),
            ("/abs", "/abs"),
            ("//abs", "//abs"),
            ("a/**", "a/**"),
            (" a/b ", "a/b"),
            ("Docs/A", "Docs/A"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(expected, resolver.normalize(raw))


class OwnedPrefixTest(unittest.TestCase):
    def test_trailing_globs_and_slashes_are_dropped_and_a_bare_glob_is_everything(self) -> None:
        cases = (
            ("a/**", "a"),
            ("a/**/**", "a"),
            ("a/*", "a"),
            ("a/b/*/**", "a/b"),
            ("**", "."),
            ("*", "."),
            ("/**", "."),
            ("", "."),
            ("a/", "a"),
            ("./a/**", "a"),
            (" a/** ", "a"),
            ("a/ /**", "a"),
            ("A/B", "A/B"),
        )
        for entry, expected in cases:
            with self.subTest(entry=entry):
                self.assertEqual(expected, resolver.owned_prefix(entry))


class InAllowedTest(unittest.TestCase):
    def test_a_prefix_contains_itself_and_what_is_under_it_but_not_a_sibling(self) -> None:
        cases = (
            ("docs/a", "docs", True),
            ("docs", "docs", True),
            ("docs-private/x", "docs", False),
            ("docsx", "docs", False),
            ("docs/a", "docs/", True),
            ("./docs/a", "./docs/", True),
            ("docs/a", " docs ", True),
            ("a", "a/b", False),
            ("", "x", False),
        )
        for path, prefix, expected in cases:
            with self.subTest(path=path, prefix=prefix):
                self.assertIs(expected, resolver.in_allowed([prefix], path))

    def test_it_is_exact_case_dot_dot_and_glob_are_taken_as_written(self) -> None:
        self.assertIs(False, resolver.in_allowed(["docs"], "Docs/a"))
        self.assertIs(True, resolver.in_allowed(["docs"], "docs/../src/x"))  # the spelling, not the target
        self.assertIs(False, resolver.in_allowed(["src"], "docs/../src/x"))
        self.assertIs(False, resolver.in_allowed(["a/**"], "a/b"))
        self.assertIs(True, resolver.in_allowed(["a/**"], "a/**/b"))

    def test_a_dot_or_blank_prefix_contains_every_path_and_an_empty_scope_none(self) -> None:
        for prefix in ("", "  ", ".", "./"):
            for path in ("x", "a/b", "", "../up"):
                with self.subTest(prefix=prefix, path=path):
                    self.assertIs(True, resolver.in_allowed([prefix], path))
        self.assertIs(False, resolver.in_allowed([], "x"))
        self.assertIs(False, resolver.in_allowed((), "."))

    def test_any_prefix_of_the_scope_is_enough(self) -> None:
        self.assertIs(True, resolver.in_allowed(["tests", "docs"], "docs/a"))
        self.assertIs(False, resolver.in_allowed(["tests", "docs"], "src/a"))


class InOwnedTest(unittest.TestCase):
    QUEUE = "automation/queue/slices.json"

    def test_ownership_ignores_case_including_unicode_case(self) -> None:
        self.assertIs(True, resolver.in_owned(["automation/queue/"], "Automation/Queue/x"))
        self.assertIs(True, resolver.in_owned(["Straße/"], "STRASSE/x"))  # casefold, not lower
        self.assertIs(True, resolver.in_owned(["docs"], "DOCS"))
        self.assertIs(False, resolver.in_owned(["docs"], "docsx"))

    def test_ownership_resolves_dot_dot_and_still_counts_the_spelling(self) -> None:
        self.assertIs(True, resolver.in_owned(["automation/queue"], "docs/../automation/queue/x"))
        self.assertIs(True, resolver.in_owned(["automation/queue"], "automation/queue/../../src/x"))
        self.assertIs(False, resolver.in_owned(["automation/queue"], "docs/../src/x"))
        self.assertIs(False, resolver.in_owned(["automation/queue"], "../automation/queue/x"))

    def test_an_owned_entrys_globs_own_its_whole_directory(self) -> None:
        for entry in ("a/**", "a/*", "a/", "a", "./a"):
            with self.subTest(entry=entry):
                self.assertIs(True, resolver.in_owned([entry], "a/b/c"))
                self.assertIs(True, resolver.in_owned([entry], "a"))
                self.assertIs(False, resolver.in_owned([entry], "ab"))
        for entry in ("**", "*", ""):
            with self.subTest(entry=entry):
                self.assertIs(True, resolver.in_owned([entry], "anything/at/all"))

    def test_an_owned_file_owns_only_itself_and_no_entries_own_nothing(self) -> None:
        self.assertIs(True, resolver.in_owned([self.QUEUE], self.QUEUE))
        self.assertIs(False, resolver.in_owned([self.QUEUE], self.QUEUE + ".bak"))
        self.assertIs(False, resolver.in_owned([], self.QUEUE))

    def test_whitespace_components_are_read_as_the_scope_gate_reads_them(self) -> None:
        # The scope gate normalizes a path, then normalizes it again before resolving it, and the
        # second pass strips what the first left at the end: "x/ /" is spelled "x/ " but resolves as "x".
        self.assertIs(True, resolver.in_owned(["x"], "x/ /"))
        self.assertIs(False, resolver.in_owned(["x/y"], "x/ /"))


class ScopeArgumentTest(unittest.TestCase):
    def test_a_bare_string_as_a_scope_is_refused_rather_than_read_letter_by_letter(self) -> None:
        # Read as an iterable, "./src" would be the prefixes ".", "/", "s", ...: "." contains everything.
        calls = (
            lambda: resolver.in_allowed("./src", "anything"),
            lambda: resolver.in_owned("automation/queue", "anything"),
            lambda: resolver.overlaps("src", ["docs"]),
            lambda: resolver.overlaps(["docs"], "src"),
            lambda: resolver.overlaps([], "src"),  # an empty first scope doesn't skip the check of the second
        )
        for call in calls:
            with self.assertRaisesRegex(TypeError, "a scope is a list of paths, not one string"):
                call()


class OverlapsTest(unittest.TestCase):
    def test_two_scopes_overlap_when_a_prefix_of_one_contains_a_prefix_of_the_other(self) -> None:
        self.assertIs(True, resolver.overlaps(["docs/", "src/a/"], ["tests/", "src/"]))
        self.assertIs(True, resolver.overlaps(["src/"], ["docs/", "src/a/"]))
        self.assertIs(False, resolver.overlaps(["docs/", "src/a/"], ["tests/", "src/b/"]))
        self.assertIs(False, resolver.overlaps(["docs"], ["docsx"]))

    def test_overlap_ignores_case_including_unicode_case(self) -> None:
        self.assertIs(True, resolver.overlaps(["docs/A/"], ["docs/a/"]))
        self.assertIs(True, resolver.overlaps(["SRC"], ["src/x.py"]))
        self.assertIs(True, resolver.overlaps(["Straße/"], ["strasse/x"]))
        self.assertIs(False, resolver.overlaps(["docs/A/"], ["docs/b/"]))

    def test_an_empty_scope_or_a_dot_claims_the_whole_repository(self) -> None:
        for whole in ([], ["."], ["./"], [""]):
            with self.subTest(whole=whole):
                self.assertIs(True, resolver.overlaps(whole, ["anything/at/all"]))
                self.assertIs(True, resolver.overlaps(["anything/at/all"], whole))


class ClosureTest(unittest.TestCase):
    def test_it_is_every_slice_reached_through_depends_on_nearest_first(self) -> None:
        chain = queue(("A", "queued", ["B"]), ("B", "queued", ["C"]), ("C", "done", []))
        self.assertEqual(("B", "C"), resolver.closure(chain, "A"))
        self.assertEqual(("C",), resolver.closure(chain, "B"))
        self.assertEqual((), resolver.closure(chain, "C"))
        wide = queue(("A", "queued", ["B", "C"]), ("B", "queued", ["D"]), ("C", "queued", ["D"]), ("D", "done", []))
        self.assertEqual(("B", "C", "D"), resolver.closure(wide, "A"))

    def test_an_unknown_dependency_is_reached_and_an_unknown_slice_reaches_nothing(self) -> None:
        dangling = queue(("A", "queued", ["B", "missing"]), ("B", "queued", ["gone"]))
        self.assertEqual(("B", "missing", "gone"), resolver.closure(dangling, "A"))
        self.assertEqual((), resolver.closure(dangling, "nowhere"))

    def test_a_slice_on_a_cycle_reaches_itself(self) -> None:
        loop = queue(("A", "queued", ["B"]), ("B", "queued", ["A"]))
        self.assertEqual(("B", "A"), resolver.closure(loop, "A"))
        self.assertEqual(("S",), resolver.closure(queue(("S", "queued", ["S"])), "S"))

    def test_the_first_record_with_an_id_is_the_one_read(self) -> None:
        twice = queue(("A", "queued", ["B"]), ("A", "queued", ["C"]), ("B", "done", []), ("C", "done", []))
        self.assertEqual(("B",), resolver.closure(twice, "A"))


class CyclesTest(unittest.TestCase):
    def test_a_queue_without_a_cycle_has_none(self) -> None:
        self.assertEqual([], resolver.cycles(queue()))
        healthy = queue(("A", "queued", ["B", "C"]), ("B", "queued", ["C"]), ("C", "done", []))
        self.assertEqual([], resolver.cycles(healthy))

    def test_a_self_dependency_two_slices_and_a_long_cycle(self) -> None:
        self.assertEqual([("S", "S")], resolver.cycles(queue(("S", "queued", ["S"]))))
        self.assertEqual([("A", "B", "A")], resolver.cycles(queue(("A", "queued", ["B"]), ("B", "queued", ["A"]))))
        ring = queue(*((f"S{i}", "queued", [f"S{(i + 1) % 5}"]) for i in range(5)))
        self.assertEqual([("S0", "S1", "S2", "S3", "S4", "S0")], resolver.cycles(ring))

    def test_a_cycle_beside_a_healthy_chain_is_reported_alone(self) -> None:
        mixed = queue(
            ("H1", "queued", ["H2"]),
            ("H2", "done", []),
            ("C1", "queued", ["C2"]),
            ("C2", "queued", ["C1"]),
            ("T", "queued", ["C1"]),  # depends on the cycle, isn't on it
        )
        self.assertEqual([("C1", "C2", "C1")], resolver.cycles(mixed))

    def test_each_cycle_starts_at_its_first_slice_in_queue_order_and_cycles_come_in_that_order(self) -> None:
        two = queue(
            ("X", "queued", ["B"]),
            ("B", "queued", ["A"]),
            ("A", "queued", ["B"]),
            ("P", "queued", ["Q"]),
            ("Q", "queued", ["P"]),
        )
        self.assertEqual([("B", "A", "B"), ("P", "Q", "P")], resolver.cycles(two))

    def test_a_tangle_is_reported_once_by_its_shortest_cycle_through_its_first_slice(self) -> None:
        tangle = queue(("A", "queued", ["C", "B"]), ("B", "queued", ["A"]), ("C", "queued", ["D"]), ("D", "queued", ["A"]))
        self.assertEqual([("A", "B", "A")], resolver.cycles(tangle))
        ties = queue(("A", "queued", ["C", "B"]), ("B", "queued", ["A"]), ("C", "queued", ["A"]))
        self.assertEqual([("A", "C", "A")], resolver.cycles(ties))  # depends_on order breaks a tie

    def test_cycles_are_ordered_by_their_first_slice_not_the_next_one(self) -> None:
        crossed = queue(("P", "queued", ["Z"]), ("A", "queued", ["B"]), ("B", "queued", ["A"]), ("Z", "queued", ["P"]))
        self.assertEqual([("P", "Z", "P"), ("A", "B", "A")], resolver.cycles(crossed))

    def test_self_dependencies_inside_a_larger_cycle_report_the_part_once(self) -> None:
        # One strongly connected part, reported once by its shortest cycle through A: A's own loop.
        both = queue(("A", "queued", ["B", "A"]), ("B", "queued", ["A", "B"]))
        self.assertEqual([("A", "A")], resolver.cycles(both))

    def test_unknown_dependencies_and_repeated_ids_are_left_to_the_integrity_check(self) -> None:
        self.assertEqual([], resolver.cycles(queue(("A", "queued", ["missing"]))))
        twice = queue(("A", "queued", []), ("A", "queued", ["A"]))
        self.assertEqual([], resolver.cycles(twice))

    def test_the_cycle_walk_refuses_a_slice_on_no_cycle(self) -> None:
        # cycles only asks for a cyclic part's shortest cycle; asked for another, it says so.
        with self.assertRaisesRegex(ValueError, "'A' is on no cycle"):
            resolver._shortest_cycle("A", {"A": ["B"], "B": []}, {"A", "B"})
        with self.assertRaisesRegex(ValueError, "'A' is on no cycle"):
            resolver._shortest_cycle("A", {"A": ["B"], "B": ["A"]}, {"A"})  # B is outside the part

    def test_a_long_queue_is_walked_without_recursion(self) -> None:
        size = 20_000
        ring = queue(*((f"S{i}", "queued", [f"S{(i + 1) % size}"]) for i in range(size)))
        found = resolver.cycles(ring)
        self.assertEqual(1, len(found))
        self.assertEqual(size + 1, len(found[0]))
        chain = queue(*((f"S{i}", "queued", [f"S{i + 1}"] if i + 1 < size else []) for i in range(size)))
        self.assertEqual([], resolver.cycles(chain))
        self.assertEqual(size - 1, len(resolver.closure(chain, "S0")))


class BlockedByTest(unittest.TestCase):
    def test_a_slice_is_blocked_by_each_dependency_not_yet_done_as_written(self) -> None:
        waiting = queue(
            ("A", "queued", ["B", "C", "missing", "D", "B"]),
            ("B", "in_progress", []),
            ("C", "done", []),
            ("D", "failed", []),
        )
        self.assertEqual(("B", "missing", "D", "B"), resolver.blocked_by(waiting, "A"))
        self.assertEqual((), resolver.blocked_by(waiting, "C"))
        self.assertEqual((), resolver.blocked_by(waiting, "nowhere"))

    def test_waiting_on_judges_a_list_of_dependencies_against_the_queue(self) -> None:
        q = queue(("B", "done", []), ("C", "blocked", []), ("C", "done", []))
        self.assertEqual(("C", "X"), resolver.waiting_on(q, ["B", "C", "X"]))  # the first C decides
        self.assertEqual((), resolver.waiting_on(q, []))


class MeetsTest(unittest.TestCase):
    def test_a_level_meets_itself_and_every_level_below_it(self) -> None:
        for achieved_rank, achieved in enumerate(resolver.PROOF_LEVELS):
            for required_rank, required in enumerate(resolver.PROOF_LEVELS):
                with self.subTest(achieved=achieved, required=required):
                    self.assertIs(achieved_rank >= required_rank, resolver.meets(achieved, required))

    def test_nothing_required_is_always_met_and_a_level_off_the_ladder_meets_nothing(self) -> None:
        for achieved in ("", "doc-only", "testflight-verified", "bogus"):
            with self.subTest(achieved=achieved):
                self.assertIs(True, resolver.meets(achieved, ""))
        for achieved in ("", "DOC-ONLY", "bogus"):
            with self.subTest(achieved=achieved):
                self.assertIs(False, resolver.meets(achieved, "doc-only"))

    def test_an_empty_achieved_value_of_any_type_meets_nothing_required(self) -> None:
        for achieved in ("", None, [], {}):
            with self.subTest(achieved=achieved):
                self.assertIs(False, resolver.meets(achieved, "doc-only"))  # ty: ignore[invalid-argument-type]

    def test_an_unknown_required_level_ranks_as_the_lowest(self) -> None:
        self.assertIs(True, resolver.meets("doc-only", "bogus"))
        self.assertIs(False, resolver.meets("bogus", "bogus"))

    def test_the_ladder_is_the_generated_one_and_its_ranks_count_from_zero(self) -> None:
        self.assertEqual(ladder.PROOF_LEVELS, resolver.PROOF_LEVELS)
        self.assertEqual({level: rank for rank, level in enumerate(ladder.PROOF_LEVELS)}, resolver.PROOF_LADDER)
        self.assertEqual("doc-only", resolver.PROOF_LEVELS[0])


class PurityTest(unittest.TestCase):
    """The resolver decides verdicts, so it reads nothing but its arguments (SPEC-015 "What stays true" 2)."""

    ALLOWED_IMPORTS = {"__future__", "posixpath", "pathlib", "collections.abc", "typing", "automation.ontology.ladder"}
    FORBIDDEN_NAMES = {"open", "input", "exec", "eval", "__import__", "compile", "globals"}

    def imports(self, source: str) -> set[str]:
        found: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                found.add(node.module or "")
        return found

    def test_the_resolver_and_its_ladder_import_only_pure_standard_modules(self) -> None:
        for name in ("resolver.py", "ladder.py"):
            source = (ONTOLOGY / name).read_text(encoding="utf-8")
            with self.subTest(module=name):
                self.assertLessEqual(self.imports(source), self.ALLOWED_IMPORTS)
                called = {node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name)}
                self.assertEqual(set(), called & self.FORBIDDEN_NAMES)

    def test_pathlib_is_used_only_for_pure_paths(self) -> None:
        source = (ONTOLOGY / "resolver.py").read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom) and node.module == "pathlib":
                self.assertEqual({"PurePosixPath"}, {alias.name for alias in node.names})

    def test_answers_do_not_depend_on_the_arguments_being_reused(self) -> None:
        q = queue(("A", "queued", ["B"]), ("B", "queued", ["A"]))
        snapshot = repr(q)
        self.assertEqual(resolver.cycles(q), resolver.cycles(q))
        resolver.closure(q, "A")
        resolver.blocked_by(q, "A")
        self.assertEqual(snapshot, repr(q))


if __name__ == "__main__":
    unittest.main()
