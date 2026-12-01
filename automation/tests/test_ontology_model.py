"""The control-plane model, ``automation/ontology/model.json``, against SPEC-015, the vocabulary and the resolver.

The model is data for readers and other tools; the resolver computes what it implies. These tests
keep the three in step: every class and property SPEC-015's tables name is declared with its domain,
range and axioms; every vocabulary concept the model names exists, and every control-plane noun of
the vocabulary that the model covers is named by exactly one class; a subclass's concept sits under
its superclass's concept in the vocabulary; every resolver function the model names exists, and every
public resolver function is named; and the proof ladder is one list wherever it appears. ``problems``
is the check, and the planted-drift tests below prove it fails on each kind of drift.
"""

from __future__ import annotations

import copy
import inspect
import json
import unittest
from pathlib import Path
from typing import Any, Callable, Mapping, get_args

from automation.ontology import ladder, resolver
from automation.schemas import models
from automation.supervisor import policy
from automation.vocabulary import generate

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = REPO_ROOT / "automation/ontology/model.json"
MODEL = json.loads(MODEL_PATH.read_text(encoding="utf-8"))
VOCABULARY = generate.load()

PREFIXES = {
    "br": "https://raelldottin.github.io/boundroom/ontology/",
    "prov": "http://www.w3.org/ns/prov#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "owl": "http://www.w3.org/2002/07/owl#",
    "skos": "http://www.w3.org/2004/02/skos/core#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
}
STANDARD_CLASSES = {"prov:Activity", "prov:Entity", "prov:SoftwareAgent", "prov:Person", "skos:Concept"}
DATATYPES = {"xsd:string"}
PROPERTY_TYPES = {
    "owl:ObjectProperty",
    "owl:DatatypeProperty",
    "owl:TransitiveProperty",
    "owl:SymmetricProperty",
    "owl:FunctionalProperty",
    "owl:ReflexiveProperty",
}
CLASS_KEYS = {"@id", "@type", "rdfs:label", "rdfs:comment", "rdfs:subClassOf", "br:identifiedBy", "br:concept", "br:resolver"}
PROPERTY_KEYS = {
    "@id",
    "@type",
    "rdfs:label",
    "rdfs:comment",
    "rdfs:domain",
    "rdfs:range",
    "owl:inverseOf",
    "br:axioms",
    "br:resolver",
    "br:assumedBy",
    "br:order",
}

# SPEC-015 "The model": its two tables and the hierarchies it lists.
SPEC_CLASSES = {"Queue", "Slice", "Attempt", "Handoff", "Decision", "Evidence", "Agent", "Person", "Component", "PathScope"}
SPEC_SUBCLASSES = {
    ("br:Lane", "br:Attempt"),
    ("br:ChildLane", "br:Lane"),
    ("br:SliceLane", "br:Lane"),
    ("br:RunNextSession", "br:Attempt"),
    ("br:Attempt", "prov:Activity"),
    ("br:Runner", "prov:SoftwareAgent"),
    ("br:Supervisor", "prov:SoftwareAgent"),
    ("br:BoundroomAgentBot", "prov:SoftwareAgent"),
    ("br:Agent", "prov:SoftwareAgent"),
    ("br:Handoff", "prov:Entity"),
    ("br:Decision", "prov:Entity"),
    ("br:Person", "prov:Person"),
}
SPEC_PROPERTIES: dict[str, tuple[str, str]] = {
    "depends_on": ("br:Slice", "br:Slice"),
    "blocks": ("br:Slice", "br:Slice"),
    "contains": ("br:PathScope", "xsd:string"),
    "overlaps": ("br:PathScope", "br:PathScope"),
    "owns": ("br:Component", "br:PathScope"),
    "meets": ("br:ProofLevel", "br:ProofLevel"),
    "attempt_of": ("br:Attempt", "br:Slice"),
    "child_of": ("br:Attempt", "br:Attempt"),
    "judged": ("br:Decision", "br:Attempt"),
}
SPEC_TRAITS = {
    "depends_on": {"owl:TransitiveProperty"},
    "overlaps": {"owl:SymmetricProperty"},
    "owns": {"owl:FunctionalProperty"},
    "attempt_of": {"owl:FunctionalProperty"},
    "child_of": {"owl:FunctionalProperty"},
    "judged": {"owl:FunctionalProperty"},
}
# The vocabulary's control-plane nouns that name one of the model's classes. The vocabulary's
# ``attempt`` is a lane's attempt record, narrower than the model's Attempt (a run_next session is one
# too), and ``checkpoint`` and ``lane-plan`` are records, not classes the spec's model declares.
CONTROL_PLANE_NOUNS = {
    "queue",
    "slice",
    "handoff",
    "decision-report",
    "lane",
    "child-lane",
    "runner",
    "supervisor",
    "allowed-paths",
    "supervisor-owned-path",
    "proof-level",
}


def public_resolver_functions() -> set[str]:
    return {
        name
        for name, value in vars(resolver).items()
        if inspect.isfunction(value) and value.__module__ == resolver.__name__ and not name.startswith("_")
    }


def _nodes(model: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
    return [node for node in model["@graph"] if node.get("@type") == kind or kind in node.get("@type", [])]


def classes(model: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {node["@id"]: node for node in _nodes(model, "owl:Class")}


def properties(model: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {node["@id"]: node for node in model["@graph"] if node["@id"] not in classes(model)}


def _broader_chain(by_id: Mapping[str, Mapping[str, Any]], concept_id: str) -> set[str]:
    found: set[str] = set()
    pending = list(by_id[concept_id]["broader"])
    while pending:
        item = pending.pop()
        if item not in found:
            found.add(item)
            pending.extend(by_id[item]["broader"])
    return found


def problems(model: Any, vocabulary: Mapping[str, Any], resolver_names: set[str]) -> list[str]:
    """Every way *model* disagrees with SPEC-015, *vocabulary* or the resolver. Empty when it agrees."""
    if not isinstance(model, dict) or not isinstance(model.get("@graph"), list):
        return ["the model must be an object with an @graph list"]
    found: list[str] = []
    context = model.get("@context", {})
    found += [f"@context: {prefix} must be {iri}" for prefix, iri in PREFIXES.items() if context.get(prefix) != iri]
    if context.get("vocabulary") != vocabulary["scheme"]["base"]:
        found.append("@context: vocabulary must be the vocabulary scheme's base")
    ids = [node.get("@id") for node in model["@graph"]]
    found += [f"{node_id}: declared twice" for node_id in sorted({i for i in ids if ids.count(i) > 1}, key=str)]
    declared = classes(model)
    props = properties(model)
    concepts = generate.concepts_by_id(vocabulary)

    # Classes.
    found += [f"{name}: SPEC-015 names this class" for name in sorted(SPEC_CLASSES) if f"br:{name}" not in declared]
    named_concepts: list[str] = []
    for class_id, node in declared.items():
        found += [f"{class_id}: unknown key {key!r}" for key in node if key not in CLASS_KEYS]
        for parent in node.get("rdfs:subClassOf", []):
            if parent not in declared and parent not in STANDARD_CLASSES:
                found.append(f"{class_id}: subClassOf names unknown class {parent!r}")
        concept = node.get("br:concept")
        if concept is not None:
            concept_id = concept.removeprefix("vocabulary:")
            if not concept.startswith("vocabulary:") or concept_id not in concepts or "/" in concept_id:
                found.append(f"{class_id}: br:concept {concept!r} isn't a vocabulary concept")
            else:
                named_concepts.append(concept_id)
        found += [f"{class_id}: resolver has no {name!r}" for name in node.get("br:resolver", []) if name not in resolver_names]

    def ancestors(class_id: str) -> set[str]:
        seen: set[str] = set()
        pending = list(declared.get(class_id, {}).get("rdfs:subClassOf", []))
        while pending:
            parent = pending.pop()
            if parent not in seen:
                seen.add(parent)
                pending.extend(declared.get(parent, {}).get("rdfs:subClassOf", []))
        return seen

    for class_id in declared:
        if class_id in ancestors(class_id):
            found.append(f"{class_id}: subClassOf makes a cycle")
    found += [
        f"{child}: SPEC-015 makes it a kind of {parent}"
        for child, parent in sorted(SPEC_SUBCLASSES)
        if parent not in ancestors(child)
    ]
    found += [
        f"vocabulary {c!r}: named by more than one class"
        for c in sorted({c for c in named_concepts if named_concepts.count(c) > 1})
    ]
    found += [f"vocabulary {c!r}: no class names it" for c in sorted(CONTROL_PLANE_NOUNS - set(named_concepts))]
    for class_id, node in declared.items():
        concept = node.get("br:concept", "").removeprefix("vocabulary:")
        for parent in node.get("rdfs:subClassOf", []):
            parent_concept = declared.get(parent, {}).get("br:concept", "").removeprefix("vocabulary:")
            if concept in concepts and parent_concept in concepts and parent_concept not in _broader_chain(concepts, concept):
                found.append(f"{class_id}: its concept {concept!r} isn't under {parent}'s {parent_concept!r} in the vocabulary")

    # Properties.
    for name, (domain, range_) in SPEC_PROPERTIES.items():
        node = props.get(f"br:{name}")
        if node is None:
            found.append(f"br:{name}: SPEC-015 names this property")
            continue
        if (node.get("rdfs:domain"), node.get("rdfs:range")) != (domain, range_):
            found.append(f"br:{name}: SPEC-015 gives it {domain} -> {range_}")
        missing = SPEC_TRAITS.get(name, set()) - set(node.get("@type", []))
        found += [f"br:{name}: SPEC-015 makes it {trait}" for trait in sorted(missing)]
    if props.get("br:blocks", {}).get("owl:inverseOf") != "br:depends_on":
        found.append("br:blocks: SPEC-015 makes it the inverse of br:depends_on")
    if props.get("br:meets", {}).get("br:order") != "vocabulary:proof-level":
        found.append("br:meets: its order is the vocabulary's proof-level ladder")
    for prop_id, node in props.items():
        found += [f"{prop_id}: unknown key {key!r}" for key in node if key not in PROPERTY_KEYS]
        types = node.get("@type", [])
        if not isinstance(types, list) or not set(types) <= PROPERTY_TYPES or not types:
            found.append(f"{prop_id}: @type must be a list of OWL property types")
        for key in ("rdfs:domain", "rdfs:range"):
            if node.get(key) not in declared and node.get(key) not in DATATYPES:
                found.append(f"{prop_id}: {key} {node.get(key)!r} isn't a declared class or datatype")
        inverse = node.get("owl:inverseOf")
        if inverse is not None and inverse not in props:
            found.append(f"{prop_id}: inverseOf names unknown property {inverse!r}")
        if not node.get("br:axioms"):
            found.append(f"{prop_id}: state its axioms")
        found += [f"{prop_id}: resolver has no {name!r}" for name in node.get("br:resolver", []) if name not in resolver_names]

    named = {name for node in model["@graph"] for name in node.get("br:resolver", [])}
    found += [f"resolver.{name}: no class or property names it" for name in sorted(resolver_names - named)]
    return found


class ModelTest(unittest.TestCase):
    def test_the_model_agrees_with_the_spec_the_vocabulary_and_the_resolver(self) -> None:
        self.assertEqual([], problems(MODEL, VOCABULARY, public_resolver_functions()))

    def test_the_proof_ladder_is_one_list_wherever_it_appears(self) -> None:
        vocabulary_ladder = generate.codes(VOCABULARY, "proof-level")
        self.assertEqual(vocabulary_ladder, list(ladder.PROOF_LEVELS))
        self.assertEqual(vocabulary_ladder, list(resolver.PROOF_LEVELS))
        self.assertEqual(vocabulary_ladder, list(get_args(models.ProofLevel)))
        self.assertEqual(vocabulary_ladder, sorted(policy.PROOF_LADDER, key=policy.PROOF_LADDER.__getitem__))

    def test_the_model_is_plain_json_ld_with_one_node_per_id(self) -> None:
        self.assertEqual(MODEL["@context"]["vocabulary"], VOCABULARY["scheme"]["base"])
        self.assertTrue(all(node["@id"].startswith("br:") for node in MODEL["@graph"]))

    def test_the_model_ships_with_the_supervisor(self) -> None:
        manifest = json.loads((REPO_ROOT / "automation/reusable-manifest.json").read_text(encoding="utf-8"))
        shipped = {entry["destination"] for entry in manifest["entries"] if entry.get("component") is None}
        self.assertIn("automation/ontology", shipped)


def planted(change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    model = copy.deepcopy(MODEL)
    change(model)
    return model


def node(model: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(item for item in model["@graph"] if item["@id"] == node_id)


class ModelDriftGuardTest(unittest.TestCase):
    """Each kind of drift, planted in a copy, fails the check (a check that passes one is broken)."""

    NAMES = public_resolver_functions()

    def assertCaught(self, model: dict[str, Any], message: str, names: set[str] | None = None) -> None:
        self.assertIn(message, problems(model, VOCABULARY, self.NAMES if names is None else names))

    def test_a_concept_the_vocabulary_lacks_or_a_family_member_is_caught(self) -> None:
        self.assertCaught(
            planted(lambda m: node(m, "br:Slice").update({"br:concept": "vocabulary:slyce"})),
            "br:Slice: br:concept 'vocabulary:slyce' isn't a vocabulary concept",
        )
        member = planted(lambda m: node(m, "br:ProofLevel").update({"br:concept": "vocabulary:proof-level/doc-only"}))
        self.assertCaught(member, "br:ProofLevel: br:concept 'vocabulary:proof-level/doc-only' isn't a vocabulary concept")

    def test_a_control_plane_noun_no_class_names_or_two_classes_name_is_caught(self) -> None:
        self.assertCaught(planted(lambda m: node(m, "br:Queue").pop("br:concept")), "vocabulary 'queue': no class names it")
        self.assertCaught(
            planted(lambda m: node(m, "br:Person").update({"br:concept": "vocabulary:slice"})),
            "vocabulary 'slice': named by more than one class",
        )

    def test_a_subclass_whose_concept_isnt_under_its_parents_is_caught(self) -> None:
        def swap(m: dict[str, Any]) -> None:
            node(m, "br:ChildLane")["rdfs:subClassOf"] = ["br:Runner"]

        swapped = planted(swap)
        self.assertCaught(swapped, "br:ChildLane: its concept 'child-lane' isn't under br:Runner's 'runner' in the vocabulary")
        self.assertCaught(swapped, "br:ChildLane: SPEC-015 makes it a kind of br:Lane")

    def test_a_missing_class_property_trait_or_inverse_is_caught(self) -> None:
        self.assertCaught(planted(lambda m: m["@graph"].remove(node(m, "br:Evidence"))), "Evidence: SPEC-015 names this class")
        self.assertCaught(planted(lambda m: m["@graph"].remove(node(m, "br:judged"))), "br:judged: SPEC-015 names this property")
        self.assertCaught(
            planted(lambda m: node(m, "br:depends_on")["@type"].remove("owl:TransitiveProperty")),
            "br:depends_on: SPEC-015 makes it owl:TransitiveProperty",
        )
        self.assertCaught(
            planted(lambda m: node(m, "br:blocks").pop("owl:inverseOf")),
            "br:blocks: SPEC-015 makes it the inverse of br:depends_on",
        )
        self.assertCaught(
            planted(lambda m: node(m, "br:owns").update({"rdfs:range": "br:Slice"})),
            "br:owns: SPEC-015 gives it br:Component -> br:PathScope",
        )

    def test_an_undeclared_domain_a_dangling_inverse_or_parent_and_a_cycle_are_caught(self) -> None:
        self.assertCaught(
            planted(lambda m: node(m, "br:owns").update({"rdfs:domain": "br:Widget"})),
            "br:owns: rdfs:domain 'br:Widget' isn't a declared class or datatype",
        )
        self.assertCaught(
            planted(lambda m: node(m, "br:blocks").update({"owl:inverseOf": "br:needs"})),
            "br:blocks: inverseOf names unknown property 'br:needs'",
        )
        self.assertCaught(
            planted(lambda m: node(m, "br:Lane").update({"rdfs:subClassOf": ["br:Gadget"]})),
            "br:Lane: subClassOf names unknown class 'br:Gadget'",
        )
        self.assertCaught(
            planted(lambda m: node(m, "br:Attempt")["rdfs:subClassOf"].append("br:ChildLane")),
            "br:Attempt: subClassOf makes a cycle",
        )
        self.assertCaught(planted(lambda m: node(m, "br:owns").update({"br:axioms": []})), "br:owns: state its axioms")
        self.assertCaught(
            planted(lambda m: node(m, "br:owns").update({"@type": ["rdf:Property"]})),
            "br:owns: @type must be a list of OWL property types",
        )

    def test_a_resolver_function_the_model_misnames_or_leaves_out_is_caught(self) -> None:
        self.assertCaught(
            planted(lambda m: node(m, "br:meets").update({"br:resolver": ["meet"]})), "br:meets: resolver has no 'meet'"
        )
        self.assertCaught(MODEL, "resolver.reachable: no class or property names it", self.NAMES | {"reachable"})
        self.assertCaught(
            planted(lambda m: node(m, "br:meets").update({"br:order": "vocabulary:decision"})),
            "br:meets: its order is the vocabulary's proof-level ladder",
        )

    def test_unknown_keys_prefixes_and_duplicates_are_caught(self) -> None:
        self.assertCaught(planted(lambda m: node(m, "br:Slice").update({"colour": "red"})), "br:Slice: unknown key 'colour'")
        self.assertCaught(planted(lambda m: node(m, "br:meets").update({"colour": "red"})), "br:meets: unknown key 'colour'")
        self.assertCaught(
            planted(lambda m: m["@context"].update({"prov": "http://example.org/prov#"})),
            f"@context: prov must be {PREFIXES['prov']}",
        )
        self.assertCaught(
            planted(lambda m: m["@context"].update({"vocabulary": "x"})),
            "@context: vocabulary must be the vocabulary scheme's base",
        )
        self.assertCaught(planted(lambda m: m["@graph"].append(copy.deepcopy(node(m, "br:Slice")))), "br:Slice: declared twice")
        self.assertEqual(["the model must be an object with an @graph list"], problems([], VOCABULARY, self.NAMES))


if __name__ == "__main__":
    unittest.main()
