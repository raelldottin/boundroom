# Boundroom

Reusable supervised automation for bounded agent work.

**Architecture direction (proposed):** The proposed top layer is a canonical **Hermes Kanban board**, **self-hosted Hindsight external project memory**, and a generated **Swarm Wiki** powered by [hermes-swarm-protocol](https://github.com/raelldottin/hermes-swarm-protocol). The existing supervisor stays beneath this layer and retains sole authority over slice execution and continuation. See [SPEC-001](docs/architecture/control-plane.md) and the [sequenced roadmap](docs/roadmap.md). These are target contracts, not yet implemented integrations. The existing Swarm Wiki requires an upstream source-adapter migration before it can read Hindsight data. Both project repositories are now `GPL-2.0-only` (this repository's license is below). The fully open-source, local-inference profile still requires audited model/dependency licenses.

`boundroom` packages a slice-based supervisor harness: queue records, context building, prompt fragments, validation ownership, handoff schemas, and stop rules for keeping AI-assisted repository work scoped and reviewable.

**Current product roadmap:** [Product Roadmap](docs/product-roadmap.md) covers shipped capabilities, next release horizons, Kanban/Hindsight/Swarm Wiki acceptance gates, product metrics, release dependencies and scoped delivery slices. The older [technical roadmap](docs/roadmap.md) remains as an implementation-history reference.

**Research proposal:** [Symphony evaluation](docs/architecture/symphony-evaluation.md) compares OpenAI Symphony's execution lifecycle with Boundroom and proposes gated, optional work on isolation, recovery, runner protocols and operational visibility. It does not authorize a scheduler, runtime migration, or deployment.

## What It Provides

- A machine-readable queue model for pre-classified implementation slices.
- A context builder that gives each run only the slice metadata and nearby evidence it needs.
- Supervisor policy checks for dependencies, allowed paths, diff budgets, and validation ownership.
- JSON handoff contracts that preserve what changed, what passed, and what risk remains.
- Prompt fragments for fresh slice runs and manual review.
- Supervised lanes ([SPEC-014](docs/architecture/supervised-lanes.md)): with `run_lanes.py`, a slice whose queue entry allows delegation can hand the supervisor a lane plan, which the supervisor checks, runs as child lanes and judges.
- Claude Code runner profiles (`parent`, `bounded`, `edits`, `unbounded`, `custom`), `bounded` by default, with a ceiling and a budget cap ([settings reference](docs/reference/settings.md)).
- An optional effectiveness benchmark under `automation/benchmark/` that consumers can leave out ([its guide](docs/workflows/effectiveness-benchmark.md)). Each run needs the owner's approval.
- Sync tooling that delivers this package to consumer repositories from a released tag or a pinned commit.

## What It Does Not Provide

- Repo-specific product rules, build commands, or release policy.
- A live work queue for your project.
- Silent commits or remote pushes for consumer repositories.
- Recursive self-spawning from inside an agent run.

Each consuming repository owns its queue, validation commands, domain docs, handoff history, and local safety policy. The reusable policy expects each task to finish with a clean GitHub stop: all touched repositories committed, pushed to their GitHub upstreams, locally clean, and even with upstream. Consumers may decide how to automate that requirement, but they should not claim a clean stop until `git status --short` is empty and `git rev-list --left-right --count HEAD...@{u}` returns `0 0`.

## Layout

- `automation/README.md` - detailed harness model and operating rules.
- `automation/benchmark/` - the optional ProgramBench effectiveness benchmark. The supervisor never imports it.
- `automation/context/` - bounded context bundle generation.
- `automation/examples/` - example queue and handoff payloads.
- `automation/ontology/` - the control-plane model behind the knowledge graph ([SPEC-015](docs/architecture/information-hierarchy.md)).
- `automation/prompts/` - base, slice, and review prompt fragments.
- `automation/reusable-manifest.json` - which files a sync delivers to consumers, and which are optional.
- `automation/schemas/` - Pydantic contract models for queues and handoffs, plus the JSON Schemas generated from them.
- `automation/supervisor/` - queue selection, stop policy, validation replay, supervised lanes, runner profiles, and agent launch orchestration.
- `automation/tests/` - harness regression tests.
- `automation/vocabulary/` - the controlled vocabulary (`terms.json`) and the generator that builds the glossary, the proof-ladder module and other pages from it.
- `docs/workflows/boundroom.md` - extraction, sync, and consumer-adoption contract.
- `plugins/boundroom/` - the agent-harness plugin (see [Agent Plugin](#agent-plugin)).
- `Tools/boundroom-sync.sh` - manifest-owned sync/check/update tool.
- `Tools/check-commit-trailers.sh`, `Tools/check_plugin_version.py`, `Tools/changelog_section.py`, `Tools/release_sbom.py` - commit and release checks, release notes, and the release SBOM.
- `Tools/mutate/` - mutation testing ([guide](docs/reference/mutation-testing.md)).

## Quick Start

Clone the package:

```bash
git clone https://github.com/raelldottin/boundroom.git
cd boundroom
```

Run lint and the standalone type check:

```bash
uv run ruff check .
uv run ty check automation/ Tools/
```

Build context for the example queue:

```bash
python3 automation/context/build_context.py \
  --queue automation/examples/example-slices.json \
  --slice-id today-continue-ui-regression-coverage
```

For real adoption, copy the example queue shape into your repository, replace the example slices with project-specific work, and set validation commands that actually exist in that repository.

## Adoption Checklist

1. Add `automation/queue/slices.json` for your repository.
2. Add `automation/handoffs/` for run artifacts.
3. Define allowed paths, validation commands, and proof levels for each slice.
4. Point `agent_command_template` at your local agent launcher.
5. Run `python3 automation/supervisor/run_next.py --dry-run` before launching a real slice.

## Continuous Integration

A pull request into `main` needs five required checks: `make reusable-check (3.11)`,
`make reusable-check (3.12)`, `Tests + coverage comment`, `No agent attribution trailers`
and `Review dependency graph diff`. The GitHub Actions configuration in `.github/` includes:

- **Quality gate** (`.github/workflows/lint.yml`) — runs `make reusable-check`,
  the same gate a consumer's sync runs before importing: `ruff check`,
  `ruff format --check`, `ty check`, the generated schema, settings-reference
  and vocabulary checks, and the full `automation/tests` suite. It runs on
  the [support matrix](#support-matrix): Python 3.11 to 3.14 on Linux, and
  Python 3.12 on macOS, and fails when `uv.lock` doesn't match
  `pyproject.toml`. Ruff and ty configuration lives in `pyproject.toml`;
  the toolchain is pinned in `uv.lock`.
- **Commit hygiene** (`.github/workflows/commit-hygiene.yml`) — on pull
  requests, `Tools/check-commit-trailers.sh` fails any added commit that
  carries an agent attribution trailer.
- **Coverage** (`.github/workflows/coverage.yml`) — runs the full
  `automation/tests` suite under `pytest --cov` on Python 3.12, measuring
  `automation/` and the top-level `Tools/*.py`, fails below
  the 88% floor set by `fail_under` in `pyproject.toml`, and comments the
  report on pull requests via `MishaKav/pytest-coverage-comment`. Tests that
  need a consumer's live queue, the Hermes CLI or the Swarm Wiki compiler
  skip when those are absent.
- **Dependency Check** (`.github/workflows/dependency-check.yml`) —
  `pip-audit` against the full package set exported from `uv.lock` on push,
  PR, and a weekly schedule. Fails when a known CVE matches a locked runtime or
  dev dependency.
- **Dependency Graph Review** (`.github/workflows/dependency-review.yml`) —
  `actions/dependency-review-action` runs on pull requests and fails the PR
  if it introduces a high-severity vulnerability.
- **CodeQL** (`.github/workflows/codeql.yml`) — code scanning of the Python
  code and the workflows on push to `main`, pull requests and a weekly
  schedule.
- **Swarm Wiki compiler** (`.github/workflows/swarm-wiki-compiler.yml`) —
  builds and checks a Hindsight-backed wiki with the pinned
  [hermes-swarm-protocol](https://github.com/raelldottin/hermes-swarm-protocol)
  compiler, and runs the compiler's acceptance tests at that pin.
- **Publish Documentation** (`.github/workflows/publish-docs.yml`) — builds
  the MkDocs Material site from `mkdocs.yml` + `docs/` on a push to `main`
  that changes `docs/`, `mkdocs.yml`, the workflow itself, `pyproject.toml`
  or `uv.lock`, or when run by hand. Deploy step probes the Pages API and
  skips with a notice until Pages is enabled.
- **Release** (`.github/workflows/release.yml`) — on a `v*` tag, which only
  a person can create, refuses a malformed tag or one not on `main`, reruns
  the quality gate, and publishes the archive, its `.sha256`, an SBOM and
  signed build provenance.
- **Mutation score** (`.github/workflows/mutation.yml`) — advisory and run
  by hand only: how many planted bugs the tests catch
  ([guide](docs/reference/mutation-testing.md)).
- **Effectiveness Benchmark** (`.github/workflows/effectiveness-benchmark.yml`)
  — run by hand only, with the owner's approval for each run
  ([guide](docs/workflows/effectiveness-benchmark.md)).
- **Dependabot** (`.github/dependabot.yml`) — weekly updates for the
  `github-actions` and `uv` ecosystems with labeled PRs.

### Manual setup that remains

The build artifacts on `main` are green by default once these files land,
but one integration requires a repository-settings action before it goes
live end-to-end:

1. **GitHub Pages**: under **Settings -> Pages**, set **Source** to
   **GitHub Actions**. The publish-docs workflow will then deploy the
   MkDocs site on the next push.

## Agent Plugin

`plugins/boundroom/` is one plugin for Claude Code, Codex and Hermes, specified in [SPEC-002](docs/architecture/agent-plugin.md). It was first released in `v0.2.0`, as `repo-automation@repo-automation`; from `v0.3.0` it is `boundroom@boundroom`, and [SPEC-005](docs/architecture/boundroom-rename.md#moving-an-installed-plugin) says how to move an install. It holds six skills and no supervisor code: status, run-next, run-lanes, evaluate-handoff, sync and settings. Each skill drives the Boundroom copy already synced into the repository you work in, and stops if there isn't one. The run-next skill runs `run_next.py --single-slice`, which runs at most one slice. The run-lanes skill, added in `v0.6.0`, runs `run_lanes.py` once, at the queue's own lane ceiling or a lower one the user gives.

Install from a release tag, such as `v0.8.0`, not from `main`:

```bash
claude plugin marketplace add raelldottin/boundroom@<tag>
claude plugin install boundroom@boundroom
```

```bash
codex plugin marketplace add raelldottin/boundroom@<tag>
codex plugin add boundroom@boundroom
```

Hermes takes only a full commit SHA, so look up the commit the tag points to first:

```bash
git ls-remote https://github.com/raelldottin/boundroom.git 'refs/tags/<tag>^{}'
```

```bash
hermes plugins install raelldottin/boundroom#plugins/boundroom --ref <commit-sha>
hermes plugins enable boundroom
```

## Operating Boundroom

- [Architecture overview](docs/reference/architecture.md): the parts, one slice from start to verdict, and who owns each piece of state.
- [Security model](docs/reference/security-model.md): what Boundroom protects, whom it trusts with what, and what it does not protect against.
- [Exit codes and errors](docs/reference/exit-codes.md): every code the supervisor and the sync tool exit with, every failure reason and every decision.
- [Troubleshooting](docs/reference/troubleshooting.md): what to do for each message a run or a sync stops with.

## Versions and compatibility

A patch release fixes things and removes nothing. A minor release may change a default or remove something, but only after an earlier release warned about it. The [compatibility and deprecation policy](docs/reference/compatibility.md) says what each kind of release may change in settings, flags, exit codes, schemas, the decision report, the sync and telemetry, and lists what is deprecated now. The [changelog](CHANGELOG.md) says what changed in each release, and the [upgrade guide](docs/workflows/upgrading.md) says how to move between releases and roll back.

### Support matrix

What each release is tested on. CI runs the full quality gate, `make reusable-check`, on every pull request and again before every release.

| Component | Tested | How |
| --- | --- | --- |
| Python | 3.11, 3.12, 3.13, 3.14 | CI on Linux (`ubuntu-latest`), each version. 3.11 and 3.12 are required checks. The project needs Python 3.11 or later. |
| Operating system | Linux, macOS | CI on `ubuntu-latest` for every Python version, and on `macos-latest` with Python 3.12. Windows isn't tested or supported. |
| Synced copy in a consumer | Python 3.11 or later with Pydantic 2 | The sync refuses a consumer interpreter without them before it writes anything. |
| Claude Code runner | 2.1.311 on macOS | Not run in CI. The RA-BD-004 canary on the owner's machine recorded this version. Runner selection and profiles are tested with fakes. |
| Codex and Hermes runners | Fakes only | Their runner paths are tested with fake CLIs. Live canaries are deferred to an approved machine. |

Adding a version is a patch or minor change. Dropping one follows the [compatibility policy](docs/reference/compatibility.md): it happens only in a minor release, and the release before it says so.

## Status

This repository is the canonical reusable automation distribution extracted from Owlory. Its existing supervisor harness is present. The P0 Kanban / external-memory / wiki integration is specified but not yet implemented; consumer smoke proof and other supervisor roadmap work follow the P0 acceptance gate. Benchmark/effectiveness work is exempt from that ordering and continues in parallel under explicit owner authorization. Treat project-specific examples as templates, not production configuration.

## Contributing

The [contribution guide](CONTRIBUTING.md) says how to set up, what a pull request needs, and who approves it: a person other than its author, with the required checks green on the approved commit. Report a vulnerability privately, as [`SECURITY.md`](SECURITY.md) describes.

## License

Boundroom is free software under the GNU General Public License, version 2 only (`GPL-2.0-only`). The full text is in [`COPYING`](COPYING). It comes with ABSOLUTELY NO WARRANTY, as `COPYING` explains.

Copyright (C) 2026 Raell Dottin.

The license covers the original code and documentation in this repository. That includes every file `automation/reusable-manifest.json` distributes to consumer repositories, among them `Tools/boundroom-sync.sh` and `docs/workflows/`. A sync places the license text beside them as `automation/COPYING`, and the release archive carries it too. Synced files keep this license inside a consumer repository. The license of the consumer's own code is the consumer's decision.

Material adapted from third parties keeps its original license and attribution; see [`THIRD-PARTY-NOTICES.md`](THIRD-PARTY-NOTICES.md).
