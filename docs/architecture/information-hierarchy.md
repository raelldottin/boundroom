# SPEC-015: an information hierarchy for Boundroom: vocabulary, ontology, knowledge graph and guardrails

Status: **proposed** in the pull request that adds it. Merging that pull request, with a person's approving review, accepts the plan and the decisions listed under "Decisions this spec asks for". Each delivery slice below is still its own pull request with its own approval. A slice marked *owner gate* needs a person's decision before the agent starts it. Nothing here is implemented until its slice says so.

Related: [SPEC-001](control-plane.md) (ownership and precedence; supervisor and worker boundary), [SPEC-013](adoption-and-evals.md) (the proposed `stop_code`), [SPEC-014](supervised-lanes.md) (lanes, lane plans, benchmark lanes F and G), [SPEC-012](effectiveness-proof.md) (Track R), [the memory interface](memory-interface.md), [the Kanban projection contract](kanban-projection.md), [the control map](../compliance/controls.md), [the roadmap](../roadmap.md) (P3, "Optional ontology").

## The request

The owner shared a slide from Frank Coyle's talk "Ontologies as Guardrails for Agents". It shows an information hierarchy with four rungs, each built on the one below:

1. **Taxonomy, a controlled vocabulary.** A defined set of terms with consistent meanings: a preferred label, synonyms and a definition for every element of the system.
2. **Ontology, a semantic model.** Classes, attributes and axioms, so a program can reason over the data: the domain and range of a property, and whether it is transitive, inverse or functional.
3. **Knowledge graph, the facts.** Entities, their properties and their relationships, linked. The slide puts them in a graph database.
4. **Guardrails, governance and compliance.** Constraints, rules and policies enforced over the rungs below: consistency, safety, quality, access and versions. The talk names a tool per job: Pydantic for well-formed data, SHACL for shapes, SPARQL for "is this claim true", SWRL-style rules for policy, PROV-O for provenance and ODRL for usage policy.

The talk's central idea: **probabilistic reasoning inside, logical constraints outside.** An agent loop is a data flow, and guardrails sit between its steps, including the PreToolUse and PostToolUse hooks of an agent harness.

Boundroom already works this way at the slice boundary. A model works inside a slice, and a deterministic supervisor judges what comes back. This spec asks what each rung would add to Boundroom, keeps what already exists, and sequences the rest as measurable slices. It applies the slide with one condition. Boundroom gets a knowledge graph as a **derived index**: rebuilt from files Boundroom already writes, written by nothing but its builder, consulted by no gate, and with a source on every fact. It never becomes a store of record. "Rung 3" explains why that keeps the slide's idea and Boundroom's rules both, and proposes the AGENTS.md wording for it.

## What Boundroom has today, rung by rung

Each row was checked against `main` at 458e06b. Where an earlier read of the repository was wrong, the row says so.

| Rung | Already there | Partly there | Missing |
| --- | --- | --- | --- |
| 1. Vocabulary | Status and proof-level enums in `automation/schemas/models.py` (`SliceStatus`, `HandoffStatus`, `ProofLevel`). The settings reference is generated from code with `settings_view.py --docs --check`. | Reason codes are documented in tables in [the exit code reference](../reference/exit-codes.md) and in [the run_lanes reference](../reference/run-lanes.md). `automation/tests/test_operator_docs.py` checks three of those tables against the source both ways, by reading the source's syntax tree: run_next's failure reasons, the decisions and the prompt errors. The earlier read said reason codes are "kept in step by hand"; three tables are not. The lane failure reasons and `lane_recovered` have no such check. | One declared list of terms, with definitions, synonyms and an owning document. Proof levels are declared twice, as the `models.ProofLevel` literal type and `policy._PROOF_LEVELS`; `automation/tests/test_policy_proofs.py` checks that they are equal and in the same order. Legacy `repo-automation` names (variables, the lock file, slice-id prefixes) appear as synonyms only in prose. |
| 2. Ontology | Implicit classes and properties: the queue's slices and `depends_on`, handoffs, attempt records (`lane_recovery.AttemptRecord`), lane plans and their children. The proof ladder is an order (`policy.PROOF_LADDER`). | **Path containment** is the relation every scope rule and lane admission rests on, and it is written several times with different case rules: `policy.scope_violations` is exact for allowed paths, and folds case and resolves `..` for supervisor-owned paths (its `_under_owned` says why); `lane_admission.paths_overlap` folds case with `casefold`; `lane_plan._owned_overlap` folds with `lower`; `runner_profile._owned_prefix` and `_covers` normalize supervisor-owned entries their own way. Each documents its own reason. Nothing gathers them in one place, and nothing checks the four against each other. **`depends_on` cycles**: `lane_plan._cycle` refuses a cycle among a plan's children, and `local_board` refuses one on a board, but `policy.validate_queue_integrity` checks only that dependencies name known slices. A queue with a cycle loads, and the slices on it are never eligible. | A declared model: which classes exist, what each property links (its domain and range), and which properties are transitive or inverse. One resolver that every caller uses. |
| 3. Knowledge graph | The facts exist, spread over files: the queue, handoffs, decision reports (`--report-file`), lane attempt records under the lane root, checkpoint refs, Git history, and GitHub's review records. `kanban_projection.py` already projects a board into slice records read-only, and compares the result with the queue (`shadow_diff`). | Each command reads the facts it needs. No command links them: from a merged commit to the slice, attempt, decision, handoff and person's approval behind it. | A linked, exportable view. |
| 4. Guardrails | Pydantic models generate `automation/schemas/*.schema.json`, checked with `generate --check`. The supervisor judges between steps: scope, file budget, verified SHA, proof ladder, validation replay, protected queue edits, lane plan checks. The runner gets per-slice permission rules from `runner_profile.slice_settings`. Memory recall keeps only results whose source still has the recorded digest (`memory.shape_recall`) and marks all recall untrusted. Bot identity is recorded by App ID and user id in the control map. | **Cross-document rules are imperative code in two evaluators**, `policy.evaluate_completion` (run_next and lanes) and `evaluate_handoff._judge`. They apply overlapping rules in different orders, and the same facts can fail on a different first rule in each. Their gate reasons are prose; SPEC-013 proposes `stop_code`, not yet built. **In-loop scope**: under the `bounded` profile (`dontAsk`), an `Edit` outside the slice's `allowed_paths` is already refused during the session, because only listed paths are allowed. Under `edits` (`acceptEdits`, the default ceiling) and `unbounded`, it isn't: the edit lands, and the final check fails the slice at the end. A file written by a Bash command is outside every `Edit` rule in every mode. A `custom` profile, or no profile, gets no settings file at all. **Provenance** is scattered: attempt records, decision reports, the benchmark's own provenance, and bot identity by App ID. | Named rules with IDs. A provenance view an auditor can query. Hooks: AGENTS.md forbids them in the plugin without a separate design decision, and the runner's settings file has none. |

### Found while writing this spec

`evaluate_handoff` never reads the handoff's own `status`. `decide` accepts a handoff that reports `failed` or `blocked` when every other gate passes, and `evaluate` then marks the slice `done` in the queue. A probe against the test suite's own `facts()` fixture returns `accept` for all three statuses. `evaluate_completion` stops on `blocked` and `failed` first, so `run_next` and `run_lanes` are not affected.

This is a bug, not ontology work, and its fix shouldn't wait for this spec. Decision 6 asks that it be fixed in its own small pull request, and RA-ONT-004 turns that fix's test into the test of rule `handoff.reports_done`. It is the kind of gap a rules table makes visible: a rule that one evaluator applies and the other silently doesn't.

## Terms

The slide's words have meanings in the semantic-web literature that Boundroom does not need all of. In this spec:

- **Vocabulary.** The machine-readable list of Boundroom's terms, `automation/vocabulary/terms.json`, shaped after SKOS: each term has an ID, a preferred label, synonyms, a definition, a broader term where it has one, the scheme it belongs to (such as `queue-status` or `reason-code`), and the document that owns its meaning.
- **Ontology.** A small declared model of Boundroom's own control plane: classes, properties with domain and range, and a few axioms (transitive, inverse, ordered). It is data plus a resolver, not an OWL reasoner.
- **Resolver.** A pure standard-library module that answers the model's questions: is this path inside that scope, what does this slice transitively depend on, does this proof level meet that one. Every caller asks it instead of reimplementing the answer.
- **Store of record.** The one place a fact is owned: the queue (or Kanban after its cutover) for task state, Hindsight for curated knowledge, the supervisor's decision reports and queue writes for gate decisions, Git for code.
- **Derived index.** A copy of facts that is rebuilt from stores of record alone, written by nothing but its builder, consulted by no gate, and sources every fact. Rung 3 defines it.
- **Projection.** A view computed from a store of record. A derived index is a projection that nothing reads to decide. The [Kanban projection](kanban-projection.md) is a different kind: `run_next` reads it, behind explicit flags, because it turns the board, a store of record, into slices. Every projection this spec adds is the first kind.
- **Knowledge graph.** In this spec, always a derived index. Never a store of record.
- **Rule.** One named check with an ID, the facts it reads, the outcome it produces and an owning document. A **rules table** is the list of rules and, for each entry point, the order it applies them in.
- **Guardrail.** A rule applied between two steps of the agent loop. A guardrail that the supervisor applies decides. A guardrail inside the runner's session is an early warning, and the supervisor's own check still decides.

## Standard terms, and Boundroom's own

Where a W3C or DCMI vocabulary already has a term for a concept, Boundroom uses that term's IRI in its exports instead of inventing one. The owner pointed to [an ontology explorer from the talk's author](https://onto-explorer.codesupreme.ai/), a keyword search over twelve standard vocabularies (schema.org, FOAF, W3C ORG, SKOS, DCTERMS, PROV-O, OWL-Time, GeoSPARQL, DCAT, ODRL, QUDT and SIOC). It lists only part of each and says itself that it matches keywords, not meaning, so it is a way to find a standard IRI, not an authority. Each term below links to its vocabulary's own specification.

| Boundroom concept | Term | Vocabulary |
| --- | --- | --- |
| A glossary term; its label, synonyms (legacy `repo-automation` names), definition, broader term and scheme | `skos:Concept`, `skos:prefLabel`, `skos:altLabel`, `skos:definition`, `skos:broader`, `skos:inScheme` | [SKOS](https://www.w3.org/TR/skos-reference/) |
| An attempt, a lane run, a validation replay, a merge | `prov:Activity`, with `prov:startedAtTime` and `prov:endedAtTime` | [PROV-O](https://www.w3.org/TR/prov-o/) |
| A decision report, a handoff, a commit, the queue or policy as read at a commit | `prov:Entity`, with `prov:wasGeneratedBy` and `prov:used` | PROV-O |
| A runner, the supervisor, `boundroom-agent[bot]` (matched by App ID) | `prov:SoftwareAgent` | PROV-O |
| A person | `prov:Person` | PROV-O |
| Who ran an activity; who an entity is attributed to | `prov:wasAssociatedWith`, `prov:wasAttributedTo` | PROV-O |
| A document's author and dates | `dcterms:creator`, `dcterms:created`, `dcterms:modified` | [DCMI Metadata Terms](https://www.dublincore.org/specifications/dublin-core/dcmi-terms/) |
| A benchmark run's results and their files | `dcat:Dataset`, `dcat:Distribution` | [DCAT](https://www.w3.org/TR/vocab-dcat-3/) |
| A time limit or duration, such as `handoff_timeout_seconds` | `time:Duration` (optional) | [OWL-Time](https://www.w3.org/TR/owl-time/) |
| A slice's scope, permissions and proof requirements, as an export view only | `odrl:Policy`, `odrl:Permission`, `odrl:Prohibition` (optional) | [ODRL](https://www.w3.org/TR/odrl-model/) |

**One term per concept.** Each concept gets one term. Where two vocabularies overlap, such as `prov:Person` and `foaf:Person`, the export uses the first and records the other as `skos:exactMatch` (for a term) or `owl:equivalentClass` (for a class), so a reader who knows the other vocabulary can follow it.

**Boundroom's own namespace, `br:`.** Nothing standard means `depends_on`, `blocks`, `owns`, path containment, the proof ladder or lane admission. Those live in a Boundroom namespace, declared with [RDFS](https://www.w3.org/TR/rdf-schema/) `rdfs:domain` and `rdfs:range` and with [OWL](https://www.w3.org/TR/owl2-overview/) traits where they hold (`owl:TransitiveProperty`, `owl:inverseOf`, `owl:FunctionalProperty`). The declarations are data for readers and other tools. Boundroom's own resolver, not an OWL reasoner, computes what they imply.

**Serialization.** Every export is plain JSON with a JSON-LD `@context` that maps its keys to `skos:`, `prov:`, `dcterms:`, `dcat:`, `time:`, `odrl:` and `br:` IRIs. A program that ignores the context reads ordinary JSON. Boundroom writes no Turtle and needs no RDF library.

**Definitions are Boundroom's own.** The vocabulary references standard IRIs and links their specifications. It doesn't copy their definition text: Boundroom writes its own definitions, and whether verbatim text from a specification may be included is a licensing question for the owner (open question 7).

**No external ontology service.** The explorer's companion tool, Onto20Q, is an external service. Pasting Boundroom's terms, queue or policy into it would publish them, so using it needs the owner's approval. No slice here uses it.

## What stays true

Each slice below tests the rules it touches.

1. **The file queue is the authority.** `automation/queue/slices.json` (or the reviewed Kanban cutover, when it happens) decides what runs. No rung adds a queue, a task store, a memory database, a coordination daemon or a wiki write path. AGENTS.md requires a separate explicit design decision for any of those, and this spec asks for none. The knowledge graph is a derived index under rung 3's four conditions, and the AGENTS.md amendment it proposes keeps every one of those bans.
2. **The supervisor stays deterministic.** Rules, the resolver and the vocabulary are pure functions over files and Git facts. No model, embedding, network call or clock decides a verdict.
3. **No new third-party dependency without the owner's approval.** Every slice here is buildable with the standard library and the dependencies Boundroom already has (Pydantic at run time; pytest and coverage for development). An RDF library such as `rdflib` or `pyshacl` could only ever be an optional extra the owner approves, never imported by the supervisor (RA-ONT-014, *owner gate*).
4. **Projections are never written back.** No projection, export, index or graph is read by `run_next`, `run_lanes`, `evaluate_handoff` or `build_context` to make a decision, and none is written to the queue, a board, memory or the wiki. An architecture test enforces the import direction.
5. **No worker self-chaining.** Nothing here lets a runner, sub-agent, hook or workflow start a slice, admit a lane, mark a slice done or approve anything. Hooks can only refuse or warn.
6. **Benchmark isolation.** The benchmark measures the hooks and component plans with its own copies of the pure functions, as benchmark lanes F and G already do with `lane_admission`. It doesn't take the live run lock or touch live boards, memory or wiki. Every benchmark run is spending and needs a person's approval.
7. **Verdicts don't change unless a slice says so.** Moving rules into a table, and callers onto the resolver, keeps every decision, reason and exit code that today's tests fix. The two places this spec does change behavior, the cycle refusal (RA-ONT-003) and the `evaluate_handoff` status bug (decision 6), say so and follow the [compatibility policy](../reference/compatibility.md).
8. **Memory and wiki text is never verification.** A tag on a memory recall says only what its reference points at. It can't raise the claim to proof, and it can't pass a gate.

## Rung 1: the vocabulary (RA-ONT-001)

A sibling pull request implements this slice in parallel as RA-ONT-001, on the layout below, which its implementer confirmed. Where its pull request differs from this section, its pull request is the record, and a follow-up updates this spec.

**What it is.** `automation/vocabulary/terms.json`, one SKOS-shaped concept per term. Each has `id`, `prefLabel`, `altLabel`, `definition`, `broader`, `inScheme` and `owner` (the document that owns its meaning), and, where they apply, `notation` (the literal code the source emits), `exitCode`, and `queueStatus` for a decision. `python -m automation.vocabulary.generate --jsonld` exports it with a SKOS `@context`, so the export is a SKOS concept scheme. Its schemes cover queue and handoff statuses, proof levels, decisions, failure reasons (run_next and lanes), prompt and rules errors, recovery codes such as `lane_recovered`, the control-plane nouns (slice, lane, child lane, attempt, handoff, decision report, checkpoint, lane plan, supervisor-owned path), and legacy synonyms: `repo-automation` for Boundroom, `REPO_AUTOMATION_*` for `BOUNDROOM_*`, `automation/repo-automation.lock` for `automation/boundroom.lock`.

**How it stays true.** The generator, standard library only, writes marked regions of [the exit code reference](../reference/exit-codes.md) (failure reasons, decisions, prompt and rules errors, lane failure reasons, and a new table of `operator_status` refusal codes, which had no rows), a fully generated `docs/reference/glossary.md`, and the proof level ladder in `automation/README.md`, which consumers receive. `--check` fails on drift, in `make reusable-check` beside the schema and settings checks. Adding a step to `reusable-check` makes a required check stricter. It doesn't weaken one. Because the README list is generated, `automation/vocabulary/` joins the sync manifest as a synced directory. No supervisor path reads the vocabulary at run time.

The drift test, `automation/tests/test_vocabulary.py`, runs both ways. It reads the `Literal` types in `models.py` (statuses, proof levels and hold reasons), the telemetry metric catalogue, `operator_status`'s codes, and, through the syntax tree, every code passed to the supervisor's failure, refusal, `ConfigError`, `CompletionDecision` and trace-failure calls:

- every code the source can produce is a term;
- every term in a code scheme is one the source can produce, or is marked as a synonym or a retired term.

`policy._PROOF_LEVELS` repeats `models.ProofLevel`. RA-ONT-001 checks the model's list against the vocabulary; RA-ONT-002 makes the policy's ladder come from the same place, or proves it equal.

**Measured.** *Drift caught*: the slice's own tests seed each kind of drift into a temporary copy (a new reason code in the source, a term no source uses, a reordered proof ladder, an edited generated table) and assert the check fails on each. A check that passes a seeded drift is a failed slice.

## Rung 2: the ontology and the resolver (RA-ONT-002, RA-ONT-003)

### The model

`automation/ontology/model.json` declares Boundroom's control-plane classes and properties. Each class names its standard term where "Standard terms" gives one (an `Attempt` is a `prov:Activity`, a `Handoff` and a `Decision` are `prov:Entity`, an `Agent` is a `prov:SoftwareAgent`, a `Person` is a `prov:Person`), and each property without a standard term is a `br:` property with its domain, range and OWL traits. It covers the control plane only. The domain ontology the roadmap's P3 names (Project, Capability, Risk, Policy, EvidenceType) stays a consumer-owned extension for later.

| Class | What it is | Identified by |
| --- | --- | --- |
| `Queue` | One slice queue file | its repository path and the commit it was read at |
| `Slice` | One queue entry | `slice_id` |
| `Attempt` | One run of a slice: a `run_next` session, or a lane | `attempt_id`, or the decision report for `run_next` |
| `Handoff` | The file a runner wrote | its path and `sha256` |
| `Decision` | The supervisor's verdict on an attempt | the decision report |
| `Evidence` | A proof file, a validation replay, a commit | path and `sha256`, or Git object id |
| `Agent` | A runner, the supervisor, or `boundroom-agent[bot]` | runner name, or GitHub App ID `5696200` and bot user id `354874784` |
| `Person` | A human actor | GitHub user id |
| `Component` | A consumer-named part of the repository (rung 4d) | consumer-chosen id |
| `PathScope` | A set of repository-relative path prefixes | its normalized prefixes |

| Property | Domain → range | Axiom | What already assumes it |
| --- | --- | --- | --- |
| `depends_on` | Slice → Slice | transitive; acyclic | `policy.dependencies_satisfied`, eligibility |
| `blocks` | Slice → Slice | inverse of `depends_on` | `policy.blocked_slice_reports`, operator status |
| `contains` | PathScope → path | transitive, reflexive; `.` and the empty list contain everything | every scope rule, lane admission, plan checks, the runner profile |
| `overlaps` | PathScope ↔ PathScope | symmetric: either contains the other | `lane_admission.paths_overlap`, `lane_plan._overlaps` |
| `owns` | Component → PathScope | functional | rung 4d |
| `meets` | proof level → proof level | a total order (the ladder) | `policy.meets_proof_level` |
| `attempt_of` | Attempt → Slice | functional | attempt records |
| `child_of` | Attempt → Attempt | functional; a child has no children | lane plans (SPEC-014) |
| `judged` | Decision → Attempt | functional | decision reports |

The proof ladder is modelled as an order, with each level meeting every level below it. Modelled as an OWL subclass ladder, it would say the same thing at more cost.

### The resolver

`automation/ontology/resolver.py`, standard library only, pure. It answers:

- `in_allowed(scope, path)`, exact, as the scope gate reads allowed paths today; `in_owned(owned, path)`, folding case and resolving `..`, as `_under_owned` reads supervisor-owned paths; and `overlaps(a, b)`, folding case, as lane admission and plan checks do. One mixed argument can't express the scope gate's two rules, so the resolver names each relation. RA-ONT-002's pull request lists every caller, the relation it uses and why, and the owner decides any difference that isn't deliberate, such as `casefold` against `lower`.
- `closure(queue, slice_id)`, the transitive `depends_on`, and `cycles(queue)`, in time linear in the number of slices and dependency edges.
- `blocked_by(queue, slice_id)`, the derived inverse.
- `meets(achieved, required)` over the vocabulary's proof ladder.

Callers move onto the resolver one at a time. Before a caller switches, an equivalence test runs the old function and the resolver over generated inputs (paths with `.`, `..`, doubled and trailing slashes, case variants, `**` suffixes, empty lists) and requires the same answers. The old function is removed only after that.

### Cycles in the queue (RA-ONT-003)

A queue whose `depends_on` has a cycle loads today, and the slices on it wait forever. RA-ONT-003 uses `resolver.cycles` in `policy.validate_queue_integrity`. That check runs inside `load_queue`, which `run_next`, `run_lanes`, `evaluate_handoff` and `operator_status` all call, so a refusal there stops all four, for every slice. It is kept narrow: only a cycle that reaches a slice still waiting to run (`queued`, `in_progress` or `blocked`) is ever refused, because only that cycle stops work; a cycle among `done`, `failed` or `deferred` slices is a warning forever. Refusing a queue that loads today is a change consumers depend on, so it follows the compatibility policy: one minor release warns on stderr and in `operator_status`, naming the cycle; the next minor release refuses it as an integrity error, with the exit code each command already uses for an invalid queue (run_next's 2). Its fixtures cover a self-dependency, a two-slice cycle, a long cycle, and a cycle beside a healthy chain; a test proves no cycle is reported for the example queue or any consumer queue the owner names.

**Measured.** Equivalence on generated inputs before each switch. The resolver's mutation score is recorded in `quality/mutation-baseline.json` ([mutation testing](../reference/mutation-testing.md)) and held at or above `policy.py`'s.

## Rung 3: the knowledge graph is a derived index, never a store of record (RA-ONT-006)

The owner asked whether Boundroom can have its own knowledge graph, and whether AGENTS.md can change to allow one. This section answers yes, under a precise rule, and decision 2 asks the owner to choose among three forms of it.

### The rule worth keeping

AGENTS.md says: "Do not add a parallel queue, task store, memory database, coordination daemon or wiki write authority without a separate explicit design decision." The rule underneath is **one store of record per fact**: the queue (or Kanban after its reviewed cutover) for task state, Hindsight for curated knowledge, the supervisor for gate decisions (its decision reports and the statuses it writes to the queue), and Git for code. The rule is not "no database". A second copy of facts is harmless when it can't disagree with the first in any way that matters, and harmful when anything treats it as the first.

So this spec separates a **store of record**, which still needs its own design decision, from a **derived index**, which meets all four of these conditions:

1. **Rebuilt from canonical sources alone.** Deleting it loses nothing, and rebuilding it gives the same facts.
2. **No writer except its builder.** No worker, runner, hook, skill or person writes to it, and nothing is written back from it to any source.
3. **Never consulted by a gate.** No supervisor decision, eligibility check, admission, plan check or context bundle reads it.
4. **Every fact carries its source.** Each node and edge is `prov:wasDerivedFrom` a file path and `sha256`, a Git object id, or a GitHub record id.

Anything that fails one condition is a store of record. This spec proposes the matching AGENTS.md wording, and leaves AGENTS.md itself unchanged: AGENTS.md is the agent's own instruction file, so the change is made in a separate pull request once the owner approves the wording (decision 2). The proposed bullet, replacing today's "Do not add a parallel queue, ..." line under "Control-Plane Architecture and Roadmap Priority":

> - Do not add a parallel queue, task store, memory database, coordination daemon or wiki write authority without a separate explicit design decision. A **derived index** is not one of these: an index rebuilt from canonical sources alone, written by nothing but its builder, consulted by no gate, and recording the source of every fact, such as the knowledge graph in SPEC-015 (`docs/architecture/information-hierarchy.md`). Anything that fails one of those conditions is a store of record and needs that decision.

### What it is (the recommended form)

`python3 -m automation.graph build` reads Boundroom's canonical files and writes one SQLite database, with the standard library's `sqlite3`, at `$XDG_STATE_HOME/boundroom/graph/<repository id>.sqlite`: outside every worktree of the repository, like the lane root. It builds into a temporary file and renames it into place, so a reader never sees half a build, and it never takes the run lock. Its inputs:

- the queue, and optionally its Git history (`--history`);
- the handoffs in the handoff directory;
- the decision reports in a `--report-file` the operator kept, if any;
- lane attempt records and the run marker under the lane root, and checkpoint refs;
- Git: base and head commits, ancestry, and which judged heads reached the integration branch;
- the vocabulary (rung 1) and the ontology model (rung 2), which give the graph its classes and terms;
- with `--github` only, GitHub's pull request, review and merge records for the repository, read through `gh api`, read-only. `BOUNDROOM_OFFLINE` refuses it, as it refuses other egress.

`python3 -m automation.graph export` prints the same facts as one JSON document with the JSON-LD `@context` from "Standard terms". `python3 -m automation.graph check` rebuilds into a temporary database and compares a canonical, sorted dump of both, so it proves the index is derivable. A SQLite file isn't byte-stable, but its sorted facts are. The database records every input and its digest, and the builder's version, so a query can tell when the index is stale. Queries open it read-only (`mode=ro`).

When a source is missing, the graph says so. A `run_next` attempt has no attempt record, so its node comes from its decision report. If no report file was kept, the attempt is a node marked `unknown`, linked to the handoff it can be seen through. The builder never infers an edge it can't source: an unknown earlier outcome is never `done`, as the [Symphony decision](symphony-decision.md) requires of reconcile.

**The Swarm Wiki's place.** SPEC-001 gives human-readable synthesis to one deterministic Swarm Wiki compiler. The graph writes no pages, summaries or prose. It holds machine-readable control-plane facts for queries, the way `operator_status` reads facts without becoming a wiki. The compiler may one day read an export as one more input; the graph never writes wiki output.

**Exports are never evidence records.** An auditor's evidence is the stores of record: the queue's history, Git and GitHub. An export is a convenience copy that anyone can re-derive with `check`. A copy attached to a release or a ticket is not the record, and nothing keeps exports as one.

**Hindsight's place.** Hindsight stays the owner of curated knowledge (design knowledge, prior solutions), below live evidence in SPEC-001's precedence. Control-plane facts don't go into Hindsight. The graph may link a slice or a decision to Hindsight memory ids, and every such link is tagged `claimed`, never verification.

Benchmark provenance stays out by default. The benchmark has its own records, and benchmarks stay isolated from live integrations.

### Why this reconciles the slide with Boundroom's rules

The slide puts a knowledge graph in a graph database. The roadmap says "no ontology database in supervisor" and "it must not become a competing task store", and AGENTS.md keeps the file queue as the authority. All of them hold:

- **It owns nothing.** Every fact in it already has a store of record. Delete the index and nothing is lost; rebuild it and it comes back with the same facts.
- **It can be stale, but it can't disagree.** There is no update path but a rebuild, so it can't drift the way a second store does. `check` and the recorded input digests say when it is stale.
- **Nothing decides from it, so it can't become a task store.** The supervisor never imports `automation.graph`: an architecture test in RA-ONT-006 fails the build if any module under `automation/supervisor/` or `automation/context/` does. No command selects work from it.
- **It is not in the supervisor, and it is not a daemon.** It is a file that a command writes when someone runs it: no process, server, port or schedule. Rebuilding it on a schedule would be a schedule, which needs a person's approval.
- **It is not a memory database.** It holds control-plane facts derived from files, not curated knowledge, and it meets all four conditions.

### What it is not for

It is not context for runners. `build_context` doesn't read it. A graph summary handed to a model would be one more agent-visible summary that SPEC-001 forbids treating as verification. It is also not Swarm protocol publication: claim, evidence and decision publications stay on canonical Kanban comments and immutable captures (SPEC-001). A later slice may read those as one more input. It never writes them.

**Measured.** `check` passes on the example repository and on a fixture with every node kind: two builds give the same sorted facts. Every node has a source, and a fixture with each source removed shows `unknown`, never an inferred edge. A test proves the builder writes only its own database and its temporary file, and another that no supervisor or context module imports it.

## Rung 4: guardrails

### 4a. A rules table (RA-ONT-004, RA-ONT-005)

`automation/supervisor/rules.py` holds the supervisor's cross-document checks as data. Each rule has an ID and an outcome code from the vocabulary, a pure predicate over facts, the facts it reads, the report fields it fills, and its owning document. Each entry point declares the order it applies its rules in, and one evaluator walks that order.

**Today's gates, as the code applies them.** RA-ONT-004 builds the table by enumerating every branch of both evaluators, not from this summary, and its first commit is that enumeration with no behavior change. In the code at 458e06b:

- **`policy.evaluate_completion`** (run_next and lanes) has six gates, in this order: the handoff reported `blocked`, or `failed`; validations, one gate over required validations and supervisor replay together; scope, one gate over four inputs (paths left dirty, paths committed, the handoff's reported paths judged by scope with the already-dirty exemption, and `files_touched`); the file budget; proofs, one gate over manual proofs and the proof level; then the `next_slice_eligibility` branches. Every failing branch also fills the other gates' fields (validation failures, out-of-scope paths, file count), so a report says more than which gate failed. Around it, `run_next` checks other things the table must also name: the handoff's existence, validity and slice (`handoff_missing`, `handoff_invalid`, `handoff_slice_mismatch`), Git measurement (`git_error`), the refusal to start on a dirty tree outside scope, changes to supervisor-owned files during the run (`changed_owned_paths`), and queue edits during the run (`stop_for_queue_edits`).
- **`evaluate_handoff._judge`** has nineteen checks, in this order: the slice exists; it is `queued`; the handoff names it; the handoff declares a `verified_commit_sha`; it says `repo_clean_status` is `clean`; it declares no dirty paths outside scope at all; the base commit exists; the head commit exists; the verified commit is head or head's handoff-only parent; the slice has a contract at base; that contract has no `delegation`; the slice is still in the queue at head; its contract fields didn't change between base and head; the diff's paths are in scope; the file budget; `files_touched` is in scope; required validations; supervisor replay; proofs. It never checks the handoff's own `status` (decision 6).

Some checks look alike and aren't the same rule. run_next judges the handoff's reported out-of-scope paths by scope, exempting paths dirty before the run; evaluate_handoff rejects any declared path. They get two rule IDs.

**The evaluator keeps groups.** A gate that checks several things at once, such as run_next's validation and scope gates, becomes a **rule group**: its members all run, the group fails if any member does, and the report gets every member's findings, as today. A plain "stop at the first failing rule" evaluator would drop fields that reports carry now, so the evaluator doesn't work that way.

**Order stays as it is.** run_next checks validations before scope; evaluate_handoff checks scope, then the file budget, then `files_touched`, then validations. The table records both orders unchanged. Whether the two entry points should share one order is a separate decision for the owner (open question 3); the table makes the difference visible instead of leaving it in two functions.

**One list of codes.** Every rule and group gets an outcome code in the vocabulary, including the checks that today only `reject` with prose, such as `handoff_not_clean` or `contract_changed` (names settled in RA-ONT-004). Where SPEC-013's proposed `stop_code` values fit (`reported_blocked`, `reported_failed`, `validation_failed`, `scope_violation`, `diff_budget_exceeded`, `proof_missing`, `limit_reached`, `review_required`, `continue`), the table uses them. If SPEC-013's `stop_code` lands first, the table adopts it; if this lands first, SPEC-013's slice reads the codes from the vocabulary.

**What reports gain.** An additive `rule_id` beside `reason`, in run_next's decision report and in `evaluate_handoff`'s JSON report. For the decision report that is "Add a field" in the compatibility policy, a patch change. `evaluate_handoff`'s report isn't a row of that policy's table yet, so RA-ONT-004 adds it there as a surface with the same rule.

**The Kanban comparison stays advisory.** `kanban_projection.shadow_diff` says of itself that it is read-only and advisory and decides nothing. RA-ONT-005 names each of its comparisons as a rule (`kanban.status_matches`, `kanban.scope_matches` and so on) so a disagreement has an ID and an owning document, but in a **separate registry that no verdict order walks**. A test fails if any entry point's order names a `kanban.*` rule. Turning a board comparison into a gate would be part of the reviewed Kanban cutover, not this spec.

**Rendering.** `rules.py --shacl` writes [SHACL](https://www.w3.org/TR/shacl/) shapes, in JSON-LD like every other export, for the rules that are constraints over recorded facts: required fields, allowed values, set membership, path patterns. The rendering is generated documentation and interchange, checked with `--check` like the other generated files. No SHACL engine runs anywhere in Boundroom unless the owner approves the optional extra (RA-ONT-014). The Python evaluator is the one that decides.

**Measured.**

- **Parity on whole reports.** Every existing test of `evaluate_completion` and `evaluate_handoff.decide` gives an equal `CompletionDecision` or `EvaluationReport`, every field, before and after: not only the same decision and reason.
- One output-based test per rule, on facts that pass every other rule.
- **A per-rule mutation score, which needs new harness work.** `Tools/mutate` scores whole modules today. RA-ONT-004 adds attribution of each mutant to the rule function whose lines it changed. A rule with a surviving mutant gets a test, or the pull request says why the mutant is equivalent. Moving code out of `policy.py` and `evaluate_handoff.py` changes their recorded baselines; if a module's score falls, lowering its baseline needs a person's approval (`--lower-baseline` with a reason).

### 4b. Provenance (RA-ONT-007, RA-ONT-008, RA-ONT-009)

**The provenance projection (RA-ONT-007)** gives rung 3's graph PROV-O's shape:

- a `Decision` (`prov:Entity`) `prov:wasGeneratedBy` an `Attempt` (`prov:Activity`, with `prov:startedAtTime` and `prov:endedAtTime`), and `prov:wasAttributedTo` the supervisor;
- the `Attempt` `prov:wasAssociatedWith` its runner and the supervisor (each a `prov:SoftwareAgent`), and `prov:used` the base commit, the queue as it stood at the base commit (its blob id), the policy block's digest, the handoff and the context bundle's digest;
- a merge commit on `main` `wasGeneratedBy` a merge, which `wasAssociatedWith` the merging actor and is linked to the approving review (`wasApprovedBy`, a Boundroom term: PROV-O has no approval property) by GitHub review id, reviewer user id and the commit the review approved;
- agents and people are identified by stable ids, not logins: `boundroom-agent[bot]` by App ID `5696200` and bot user id `354874784`, because a rename changes the login (AGENTS.md, Identity and audit).

GitHub facts come from `--github` only. Its tests use recorded API responses, never a live call.

**Control-map queries (RA-ONT-008).** Each row of [the control map](../compliance/controls.md) whose evidence lives in Git or GitHub gets a named query over the provenance projection, written as a Python function, with no SPARQL engine. Examples:

- *CC8.1, approval by someone other than the author*: every commit on `main` in a period came from a pull request with an approving review whose reviewer id is neither the pull request author's nor the bot's, and whose `commit_id` is the pull request's head when it merged. Squash and rebase merges put a new commit on `main`, so the query compares the review with the pull request's head, not with the commit on `main`.
- *CC6.1, the agent's actions carry its identity*: every pull request and commit attributed to the agent carries bot user id `354874784`. This is a consistency check, not CC6.1 evidence. The failure CC6.1 cares about is the agent writing with a person's credentials, and such a write looks like the person's in every record this query can read. The control map holds that control "by process", and this query can't change that.
- *Releases*: every `v*` tag points at a commit on `main`, and its release assets came from `release.yml`.

Each query reports its evidence: the pull request, review id and commit. The control map's agent-side follow-up, "a scheduled export of ruleset configuration and recent pull request reviews", becomes running these queries on a schedule. That schedule needs a person's approval. This slice only makes the queries runnable by hand.

**What a memory points at (RA-ONT-009).** A recall result carries `evidence_ref` ([memory interface](memory-interface.md)), but the adapter checks only that it is present: the digest check covers `source_path`, and `evidence_ref` is text the memory server returns. So a tag can't say who asserted a memory. RA-ONT-009 tags each kept result with **what its reference points at**, checked locally with no network call:

| Tag | When |
| --- | --- |
| `ref:commit` | the reference names a commit that exists in the repository |
| `ref:handoff` | the reference names a handoff file that exists, at its recorded digest when one is given |
| `ref:pull-request` | the reference is shaped like this repository's pull request URL or number; nothing is fetched |
| `ref:unknown` | anything else |

A tag says the reference resolves. It doesn't say the recalled text is supported by what it points at, and it never says a person approved anything: approval lives in GitHub and is read only by the provenance queries. The untrusted notice stays on every recall, and no tag passes a gate.

**Measured.** Each control query has a passing and a failing fixture. RA-ONT-008's pull request runs every query once over this repository's own history and attaches the result. For RA-ONT-009, tests prove the tagging makes no network call and tags a reference to a missing commit or file `ref:unknown`, and mutation of the tagging function leaves no survivor on those properties.

### 4c. Scope hooks in the runner's session (RA-ONT-010, RA-ONT-011)

The supervisor already writes a per-slice settings file for a Claude Code runner under a runner profile (`runner_profile.slice_settings`). RA-ONT-010 adds two hooks to that file, behind a new setting `BOUNDROOM_CLAUDE_SCOPE_HOOKS`, off by default (a patch may add a setting that is off by default).

- **PreToolUse on `Edit`, `Write`, `MultiEdit` and `NotebookEdit`.** The hook reads the tool's target path, makes it repository-relative to the session's worktree, and asks `resolver.contains` whether the slice's scope holds it, with the same exceptions the final check makes: the handoff is allowed, supervisor-owned paths are refused. A path the final check couldn't see is allowed too: before refusing, the hook asks `git check-ignore`, because the final check reads `git status` and never sees an ignored file. A refusal returns the reason and the slice's allowed paths to the model, so it can change course instead of finishing work the supervisor will fail.
- **After each `Bash` call.** A Bash command can write anywhere the sandbox lets it, and no `Edit` rule covers it. The hook compares with the scope what the final check will read: paths changed since the base commit, committed (an allowed `git commit -a` can commit a tracked file outside scope) or left dirty. It registers for PostToolUse and, where the harness has one, for the failure event too, because PostToolUse fires only when a call succeeds, and a validation that writes outside scope and then fails would otherwise go unseen. It can't undo a write. It tells the model which path is out of scope, while there is still time to revert it. Writes it still misses count as false negatives in RA-ONT-011.

Each hook writes a start sentinel on its first call and appends one line per verdict (tool, path, verdict, time) to a file in the run's temporary directory, outside the repository. After the session, the supervisor adds the counts to the decision report as an optional `scope_hooks` block (an additive field) and as span events. With no sentinel, the block says `not_run`, never zero refusals: hooks that a managed `allowManagedHooksOnly` setting, a user's `disableAllHooks` or a crash turned off must not read as hooks that found nothing. The hook never answers `allow`; it can only refuse or stay silent, so it can't widen what the permission rules allow, and a test checks that.

What this is, and what it isn't:

- **It is an early warning, not enforcement.** The supervisor's final check still judges every slice and is the only gate. The hooks are a probabilistic loop's logical constraint applied sooner, not a replacement for the one applied last. A user setting such as `disableAllHooks`, or a hook that crashes (Claude Code treats a crash as non-blocking), turns them off, and the final check is unchanged.
- **It is the runner profile, not the plugin.** AGENTS.md forbids hooks in the plugin without a separate design decision, and that rule is untouched: the plugin stays skills and manifests. These hooks exist only in the settings file the supervisor writes for one session, from the reviewed queue, like its permission rules. Decision 3 asks the owner to accept that distinction.
- **It covers Claude Code only.** Codex and Hermes runners have no equivalent here, and get the final check as today.
- **It refuses only what the final check would fail.** A refusal of a write the final check would allow is a bug. The hook and the final check share the resolver, and RA-ONT-010's tests run both over the same corpus of paths and require them to agree.
- **The runner can reach it under `edits` and `unbounded`.** The supervisor copies the hook script, with the slice's scope, into the run's temporary directory outside the repository, as it does the settings file, and the settings name that copy by absolute path. Only `bounded` runs in a sandbox, where RA-ONT-010's tests check that a Bash command can't write the copy. Under `edits` there is no sandbox, and the slice's required validations run repository code the runner may edit, so a determined runner can change or remove the hook. That is one more reason the hooks are a warning, and why a missing sentinel reads `not_run`.

**Measured (RA-ONT-011, *owner gate*: spending).** Track R's supervised arm runs `bounded` (`trackr/driver.py`), where an out-of-scope `Edit` is already refused, so the hooks there can only show the Bash check's effect. The measurement adds a supervised arm under `edits`, where the hooks add the most and where open question 4 would turn them on, run with and without hooks, beside the `bounded` arm with and without them. It is a new arm, built and preregistered before any run. It reports:

- how many sessions the hooks refused or warned in, and how many of those still ended `scope_violation`;
- **time to rejection**: from the first out-of-scope write to its refusal in the session, against from that write to the end of the session, when the final check fails it today;
- **tokens on doomed sessions**: tokens spent after the first out-of-scope write in sessions that end in `scope_violation`, with and without the hooks;
- false refusals: hook refusals the final check would have allowed. The target is zero, and any is a bug;
- the hooks' own cost: time per hook call, and session time with and without.

The benchmark builds its settings with its own copy of the pure settings function and doesn't take the live run lock.

### 4d. Components in lane plans (RA-ONT-012, RA-ONT-013)

A lane plan names each child's `allowed_paths` directly. A planning model has to guess paths, and benchmark lanes F and G record how often it guesses wrong as the plan-valid rate (SPEC-014).

RA-ONT-012 lets a consumer name parts of its repository once, in a consumer-owned `automation/components.json`:

```json
{"components": [{"id": "lexer", "paths": ["src/lexer/", "tests/lexer/"], "description": "Tokenizer"}]}
```

A child in a lane plan may then give `components: ["lexer"]` in place of, or beside, `allowed_paths`. The controller resolves components to paths through the resolver **before** the existing plan checks, records the resolved paths in the plan report, and judges the child on paths exactly as today. The map is read at the slice's base commit, so a runner can't widen a component in the diff under judgement; the consumer should list the file as supervisor-owned. An unknown component id is a plan rule broken, `lane_plan_invalid`. The lane plan schema gains an optional field, which a patch release may add.

The component map is the consumer's, like its queue: the sync never writes it. It is the first piece of the roadmap's consumer-owned typed IDs, and the only one this spec brings forward.

**Measured (RA-ONT-013, *owner gate*: spending).** ProgramBench builds programs from nothing, so a component map can't exist before planning there, and F and G on ProgramBench keep path plans. The comparison runs on brownfield tasks instead, Track R's frozen task set, where a person writes the component map before any run, blinded from the solutions as Track R's scope writers are. Track R has two arms today, U and S, both on `run_next --single-slice`, and its tasks are single bounded slices. So this needs a delegation arm built for Track R (a planning session and a lane plan per task, checked by the pure plan checks, as F and G do), and it is preregistered before any run: the tasks, the planner, the map writer's instructions and the metric. A single-slice task gives a planner little to split, so the preregistration says which tasks are large enough to plan, and a result on few tasks is reported as such. It reports the plan-valid rate with path plans against component plans for the same planner and tasks, and how often children were held back by overlaps. A component map that doesn't raise the plan-valid rate is a finding, and the field stays optional.

## What this spec rejects

- **A graph store of record, a graph server, or a SPARQL endpoint.** Rung 3's index is a SQLite file a command rebuilds, not a service, and nothing treats it as the record. A dedicated graph engine (Oxigraph, Neo4j or the like) would be a new dependency or service, which only the owner can approve (decision 2, option C).
- **An OWL or SWRL reasoner at run time.** The model is small enough that a pure resolver answers every question the supervisor asks, with output-based tests.
- **Facts a model extracted.** Every node and edge in a projection comes from a file, Git or GitHub record. Nothing in it comes from a model's reading of prose.
- **Writing any projection back**, to the queue, a board, memory or the wiki.
- **Graph or memory summaries as runner context or as verification.**
- **Hooks in the plugin, and hooks described as enforcement.**
- **ODRL as a source of policy.** Boundroom's rules are AGENTS.md, the queue and the runner profile. A slice's scope and permissions may be exported as an `odrl:Policy` view for other tools to read, but nothing reads an ODRL document to decide anything, so it can't become a second place the rules live.

## Delivery slices

| Slice | What | Needs | Measured by |
| --- | --- | --- | --- |
| RA-ONT-001 | The vocabulary: `terms.json`, generated reference tables, drift test both ways (in progress as its own pull request) | — | Seeded drift caught in each direction |
| RA-ONT-002 | The control-plane model and the resolver; callers moved one at a time behind equivalence tests | 001 | Equivalence on generated inputs; resolver mutation score in the baseline |
| RA-ONT-003 | `depends_on` cycles: a warning for one minor release, then an integrity error | 002 | Cycle fixtures; no false report on the example or named consumer queues |
| RA-ONT-004 | The rules table, enumerated from every branch of both evaluators; one evaluator with rule groups, each order unchanged; a code per rule; `rule_id` in both reports; per-rule mutation attribution in `Tools/mutate` | 001; the decision 6 fix | Whole-report parity; one output-based test and a mutation score per rule |
| RA-ONT-005 | The Kanban shadow diff as named rules in a registry no verdict walks; SHACL rendering as checked output | 004 | Each shadow-diff field maps to a rule; rendering `--check` |
| RA-ONT-006 | The knowledge graph as a derived index: a SQLite build from canonical files, a JSON-LD export, input digests, `check`, the import-direction test (the form decision 2 chooses) | 001, 002 | Two builds give the same sorted facts; every node sourced; missing sources shown as `unknown` |
| RA-ONT-007 | Provenance in PROV-O's shape; GitHub facts behind `--github` | 006 | Recorded-response fixtures; identities by id, not login |
| RA-ONT-008 | Control-map queries, run by hand | 007 | A passing and a failing fixture per query; one run over this repository attached |
| RA-ONT-009 | Reference-kind tags on memory recall in `build_context`, local checks only | 002 | No network call; unresolvable references tagged `ref:unknown`; no surviving mutant on those properties |
| RA-ONT-010 | Scope hooks in the per-slice settings, off by default; start sentinel and `not_run` | 002 | Hook and final check agree on a path corpus; never answers `allow`; time per hook call |
| RA-ONT-011 | *Owner gate:* the hooks measured in Track R, with a new preregistered `edits` arm beside `bounded` (spending) | 010 | Refusals, time to rejection, tokens on doomed sessions, false refusals and misses |
| RA-ONT-012 | The component map and `components` in lane plans | 002 | Plan checks judge resolved paths; unknown ids refused |
| RA-ONT-013 | *Owner gate:* a preregistered Track R delegation arm, component plans against path plans (spending) | 012 | Plan-valid rate, overlap holds |
| RA-ONT-014 | *Owner gate:* an optional RDF extra to validate exports and SHACL renderings, only if the owner wants it (a dependency) | 005, 006 | The extra is never imported by the supervisor; exports validate |

Slices 002 to 004, 009, 010 and 012 change supervisor or context code. Decision 1a asks to put 001 to 009 ahead of the open P0 gate, and decision 1b asks separately about 010 and 012. Merging RA-ONT-001 to 010 and 012 changes no verdict, apart from RA-ONT-003's refusal after its warning release. RA-ONT-010 changes nothing until someone turns the hooks on.

## Performance

AGENTS.md asks a change to say when it adds file, network or subprocess work to the supervisor, policy, validation or context paths, or makes their cost grow with queue, handoff, document or repository size. Per slice:

- **Vocabulary (001).** One read of `terms.json` per process, or none if RA-ONT-001 generates a module from it. Constant: it doesn't grow with the queue.
- **Resolver (002, 003).** Path containment costs what it costs today. Cycle detection adds a walk of the dependency graph to each queue load, linear in slices plus `depends_on` edges, and `load_queue` runs a few times per slice. No file or subprocess work.
- **Rules (004, 005).** The same predicates over the same facts, plus a list lookup. No new file, network or subprocess work; the facts are gathered as today, lazily in `evaluate_handoff`.
- **Graph and provenance (006 to 008).** Not on any supervisor path, and only when a person runs them. A build reads every input and writes one SQLite file outside the repository; its cost grows with the number of handoffs, attempt records and, with `--history`, the queue's Git history. `--github` makes network calls, paged, one per pull request. Queries read the index, not the sources.
- **Memory tags (009).** On the context path, only when memory is configured: one file read or `git cat-file -e` per kept recall result, bounded by the memory budget's `max_results`. No network call.
- **Hooks (010).** Not on a supervisor path, but in the runner's session: a Python start per file-tool call (tens of milliseconds), `git check-ignore` only before a refusal, and `git status` after each Bash call, which grows with repository size. RA-ONT-011 measures it, and the setting stays off until it has.
- **Components (012).** One read of the component map at the base commit per lane plan, bounded by the number of components.

## Decisions this spec asks for

Merging this spec records these decisions. A reviewer who disagrees with one should say so in review.

1. **Ordering.** The roadmap puts the ontology at P3, "only after stable board/memory/wiki + supervisor adoption", and AGENTS.md puts the P0 gate before expanding the supervisor. This spec asks two separate things:
   - **a.** Bring the **projection and check** parts forward, ahead of P3's precondition and of the open P0 gate: RA-ONT-001 to 009. They add no store of record and no authority; the supervisor changes among them (the resolver, the cycle check, the rules table) reorganize or harden checks Boundroom already makes, and the derived index lives outside the supervisor.
   - **b.** Separately, whether **RA-ONT-010** (scope hooks: a new setting and new runner settings) and **RA-ONT-012** (components: a new lane plan field and a consumer file; Component is also in P3's own list) may go ahead of P0. They are supervisor expansions, as SPEC-014's lanes were. Without a yes to b, they wait for P0.
   
   The domain ontology, typed Project, Capability, Risk, Policy and EvidenceType ids as consumer-owned extensions, stays P3. Benchmark slices RA-ONT-011 and 013 are benchmark work, exempt from P0 ordering, and each run still needs approval.
2. **A knowledge graph as a derived index, and the AGENTS.md wording for it.** Boundroom may keep a knowledge graph that meets rung 3's four conditions: rebuilt from canonical sources alone, no writer but its builder, consulted by no gate, a source on every fact. Anything that fails one is a store of record and still needs its own design decision. Rung 3 gives the proposed AGENTS.md wording; once the owner approves it, the agent opens a separate pull request that changes only that bullet. The owner chooses the form:
   - **A. JSON-LD export only.** No database file. Every query rebuilds from sources.
   - **B. A rebuildable SQLite index plus the JSON-LD export (recommended).** The standard library's `sqlite3`, no new dependency, one file outside the repository, rebuilt atomically. It makes the control-map queries and provenance walks cheap without adding anything that can disagree with its sources.
   - **C. A dedicated graph engine,** such as Oxigraph or Neo4j. Native graph queries, at the cost of a new dependency or service, its license, and a running process, which the "no coordination daemon" rule would have to weigh. Only the owner can choose this, and this spec doesn't recommend it.
3. **Hooks in the runner profile.** The supervisor may write PreToolUse and PostToolUse hooks into the per-slice settings file for a Claude Code runner, off by default, as an early warning the final check still overrules. The AGENTS.md rule on plugin hooks is unchanged.
4. **One order per entry point, unchanged.** The rules table keeps run_next's and evaluate_handoff's orders as they are today. Unifying them is a separate decision (open question 3).
5. **Refusing cyclic queues.** A warning for one minor release, then refusal.
6. **The `evaluate_handoff` status bug** is fixed now, in its own pull request, without waiting for this spec's slices: a handoff that reports `blocked` or `failed` is rejected with its status as the reason, and the queue is left as it is, neither `done` nor rewritten to the handoff's status. For those inputs the command exits 1 instead of 0. That is a patch bug fix under the compatibility policy, with a release note.
7. **No new dependency.** Every slice uses the standard library and today's dependencies. An RDF extra is RA-ONT-014's owner gate and is never imported by the supervisor.

## Open questions for the owner

1. **Term identifiers.** Give each term an IRI at the documentation site's generated glossary page (`https://raelldottin.github.io/boundroom/reference/glossary/#<term>`), so a JSON-LD export's terms resolve to their definitions (proposed), or a `urn:boundroom:` name that resolves nowhere.
2. **Where the index lives.** One SQLite file per repository under `$XDG_STATE_HOME/boundroom/graph/` (proposed), or a path the operator names. Exports are never evidence records either way; an auditor re-derives them.
3. **One rule order.** Keep run_next's and evaluate_handoff's different orders (proposed for now), or move both to one order, which changes which reason a slice that breaks two rules reports.
4. **Hooks by default.** After RA-ONT-011's measurement, turn the hooks on by default for the `edits` ceiling, where they add the most, or keep them opt-in.
5. **Consumers extending the vocabulary.** Whether a consumer may add its own schemes, such as its components and domain terms, in a consumer-owned file the sync never writes (proposed for P3). RA-ONT-001 already syncs Boundroom's own vocabulary to consumers.
6. **Who writes the Track R component map** for RA-ONT-013, under the same blinding as Track R's scope writers.
7. **Verbatim definitions from standards.** Boundroom writes its own definitions and links the specifications (proposed). Copying definition text from W3C or DCMI specifications would depend on their licenses, which is the owner's decision.
8. **A graph engine other than SQLite.** Oxigraph, Neo4j or `rdflib` would each be a new dependency with its own license, which is the owner's decision (decision 2, option C). None is proposed.
