from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence


REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from automation.context import memory
from automation.supervisor import policy


POLICY_SENTENCE = (
    "A run may recommend the next slice, but only the supervisor may continue, "
    "and only into a pre-classified adjacent slice that passes scope, validation, "
    "and diff-budget gates."
)

CORE_DOCS = [
    ("AGENTS.md", "repo operating contract"),
    ("automation/README.md", "automation harness loop"),
    ("Gymphant/Docs/ARCHITECTURE.md", "boundary model"),
    ("docs/architecture/boundaries.md", "boundary model"),
    ("docs/workflows/validation.md", "validation workflow"),
    ("docs/workflows/agent-handoff.md", "handoff workflow"),
]

DOMAIN_DOCS = {
    "automation": [("automation/README.md", "automation harness contract")],
    "repo-tooling": [("automation/README.md", "automation harness contract")],
}


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a bounded context bundle for one queued slice.")
    parser.add_argument("--slice-id", required=True, help="Queue slice_id to package.")
    parser.add_argument("--queue", default="automation/queue/slices.json", help="Path to the live or example queue JSON file.")
    parser.add_argument("--handoff-dir", default="automation/handoffs", help="Directory containing prior handoff artifacts.")
    parser.add_argument("--output", help="Optional file path for the generated JSON bundle. Defaults to stdout.")
    parser.add_argument(
        "--max-doc-chars", type=int, default=2500, help="Maximum characters to keep from each selected document excerpt."
    )
    parser.add_argument("--memory-config", help="Optional operator-reviewed Hindsight project-to-bank map (JSON).")
    parser.add_argument("--memory-project", help="Project whose granted bank to recall from; required with --memory-config.")
    return parser.parse_args(argv)


def build_context_bundle(
    repo_root: Path,
    queue_path: Path,
    handoff_dir: Path,
    slice_id: str,
    max_doc_chars: int = 2500,
    memory_config: Optional[memory.MemoryConfig] = None,
    memory_project: Optional[str] = None,
    queue_data: Optional[dict[str, Any]] = None,
    *,
    now: Callable[[], datetime] = memory.utc_now,
    environ: Optional[Mapping[str, str]] = None,
    running_handoff: Optional[Path] = None,
) -> dict[str, Any]:
    # ``now`` must return an aware UTC datetime: ``generated_at`` is its ISO form, unconverted.
    # ``running_handoff`` is the handoff path of a run already under way that the bundle is for (a
    # run_lanes revision or proof session): that run's own handoff is never its last attempt.
    # A caller that already holds the queue (a Kanban projection has no file) passes it in.
    if queue_data is None:
        queue_data = policy.load_queue(queue_path)
    slice_record = policy.find_slice(queue_data, slice_id)
    if slice_record is None:
        raise KeyError(f"Unknown slice_id: {slice_id}")
    generated_at = now()

    # One read of the handoff directory serves both lookups.
    handoffs = policy.HandoffIndex(handoff_dir)
    previous_handoff = find_previous_handoff(
        queue_data=queue_data, slice_record=slice_record, handoff_dir=handoff_dir, handoffs=handoffs
    )
    compact_previous_handoff = compact_handoff(previous_handoff)
    # The slice's own latest handoff, when it has been run before. Handoff tokens are UTC.
    previous_attempt = handoffs.latest_attempt(
        slice_record["slice_id"],
        until=generated_at.astimezone(timezone.utc).strftime(policy.HANDOFF_TOKEN_FORMAT),
        excluding=() if running_handoff is None else (running_handoff.name,),
    )

    document_specs = resolve_document_specs(slice_record=slice_record, repo_root=repo_root)
    documents = load_documents(repo_root, document_specs, max_doc_chars=max_doc_chars)

    bundle: dict[str, Any] = {
        "generated_at": generated_at.isoformat(),
        "policy_sentence": POLICY_SENTENCE,
        "repo": {
            "root": str(repo_root),
            "branch": git_output(repo_root, ["git", "branch", "--show-current"]),
            "head": git_output(repo_root, ["git", "rev-parse", "HEAD"]),
        },
        "slice": summarize_slice(slice_record),
        "queue": build_queue_metadata(queue_data, slice_record),
        "validation_ownership": summarize_validation_ownership(slice_record),
        "previous_handoff": compact_previous_handoff,
        "previous_handoff_summary": render_previous_handoff_summary(compact_previous_handoff),
        # A slice never run before gets no key at all, so its bundle is exactly what it was before.
        **previous_attempt_section(previous_attempt),
        "execution_constraints": build_execution_constraints(slice_record),
        "handoff_template": build_handoff_template(slice_record),
        "documents": documents,
    }
    # Without a memory map the bundle is exactly what it was before RA-CP-003: no key at all.
    if memory_config is not None:
        if not memory_project:
            raise policy.ConfigError("a memory config needs the project whose bank to recall from")
        bundle["memory"] = memory.recall_section(memory_config, memory_project, slice_record["title"], repo_root, environ=environ)
    return bundle


# The slice brief's optional fields, in the order the bundle and the prompt show them. A slice that sets
# none gets the bundle and prompt it got before they existed.
SLICE_BRIEF_FIELDS = ("acceptance_criteria", "edge_cases", "non_goals")
SLICE_BRIEF_CONSTRAINTS = {
    "acceptance_criteria": "Meet every item in acceptance_criteria, and say in the handoff summary how each was met",
    "edge_cases": "Handle every item in edge_cases, with a test where one fits",
    "non_goals": "Leave every item in non_goals out of this slice",
}


def slice_brief(slice_record: dict[str, Any]) -> dict[str, list[str]]:
    """The slice brief fields *slice_record* sets, absent and empty ones left out."""
    return {field: slice_record[field] for field in SLICE_BRIEF_FIELDS if slice_record.get(field)}


def summarize_slice(slice_record: dict[str, Any]) -> dict[str, Any]:
    return {
        "slice_id": slice_record["slice_id"],
        "title": slice_record["title"],
        "status": slice_record["status"],
        "priority": slice_record["priority"],
        "domain": slice_record["domain"],
        "allowed_paths": slice_record["allowed_paths"],
        "required_validations": slice_record["required_validations"],
        "depends_on": slice_record["depends_on"],
        "max_files_changed": slice_record["max_files_changed"],
        "notes": slice_record["notes"],
        **slice_brief(slice_record),
    }


def build_queue_metadata(queue_data: dict[str, Any], slice_record: dict[str, Any]) -> dict[str, Any]:
    dependency_status: list[dict[str, Any]] = []
    for dependency_id in slice_record["depends_on"]:
        dependency_record = policy.find_slice(queue_data, dependency_id)
        dependency_status.append(
            {
                "slice_id": dependency_id,
                "title": dependency_record["title"] if dependency_record else "",
                "status": dependency_record["status"] if dependency_record else "missing",
            }
        )

    adjacent_queued_slices: list[tuple[int, int, dict[str, Any]]] = []
    for index, candidate in enumerate(queue_data["slices"]):
        if candidate["slice_id"] == slice_record["slice_id"]:
            continue
        if candidate["status"] != "queued":
            continue
        if (
            candidate["domain"] == slice_record["domain"]
            or slice_record["slice_id"] in candidate["depends_on"]
            or candidate["slice_id"] in slice_record["depends_on"]
        ):
            adjacent_queued_slices.append((candidate["priority"], index, candidate))

    adjacent_queued_slices.sort(key=lambda item: (item[0], item[1]))

    return {
        "version": queue_data["version"],
        "policy": {
            "consecutive_autonomous_limit": queue_data["policy"]["consecutive_autonomous_limit"],
            "handoff_timeout_seconds": queue_data["policy"]["handoff_timeout_seconds"],
        },
        "dependency_status": dependency_status,
        "adjacent_queued_slices": [
            {
                "slice_id": candidate["slice_id"],
                "title": candidate["title"],
                "priority": candidate["priority"],
                "domain": candidate["domain"],
                "depends_on": candidate["depends_on"],
                "notes": candidate["notes"],
            }
            for _, _, candidate in adjacent_queued_slices[:5]
        ],
    }


def summarize_validation_ownership(slice_record: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"command": ownership.command, "tier": ownership.tier, "reason": ownership.reason}
        for ownership in policy.classify_validation_ownerships(slice_record["required_validations"])
    ]


def build_execution_constraints(slice_record: dict[str, Any]) -> list[str]:
    return [
        f"Stay within allowed_paths: {', '.join(slice_record['allowed_paths'])}",
        f"Keep changed files at or below max_files_changed={slice_record['max_files_changed']}",
        "Preserve ownership boundaries for domain, application, and adapter code",
        f"Run required validations exactly: {', '.join(slice_record['required_validations'])}",
        "Name the highest proof level reached and any relevant missing proof levels",
        *(SLICE_BRIEF_CONSTRAINTS[field] for field in slice_brief(slice_record)),
        "Write one honest JSON handoff before exiting",
    ]


def build_handoff_template(slice_record: dict[str, Any]) -> dict[str, Any]:
    return {
        "slice_id": slice_record["slice_id"],
        "status": "done",
        "summary": f"<describe what changed for {slice_record['title'].lower()}>",
        "files_touched": ["<repo-relative-path>"],
        "validations_passed": slice_record["required_validations"],
        "validations_failed": [],
        "proof_level": "<highest proof level reached>",
        "missing_proof_levels": ["<proof levels still missing, if relevant>"],
        "contract_status_changes": [
            {
                "contract": "<contract or product/workflow rule>",
                "before": "<status before this slice>",
                "after": "<status after this slice>",
                "proof": ["<validation or artifact supporting the change>"],
            }
        ],
        "residual_risks": ["<remaining risk or 'No known residual risk.'>"],
        "recommended_next_slice": "",
        "recommended_next_reason": "",
        "repo_clean_status": "<clean|dirty|unknown>",
        "git_mirror_status": "<mirrored|not-mirrored|not-relevant|not-checked>",
        "dirty_paths_outside_scope": [],
        "timestamp": "<UTC ISO-8601 timestamp>",
    }


def compact_handoff(handoff: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if handoff is None:
        return None

    return {
        "slice_id": handoff["slice_id"],
        "status": handoff["status"],
        "summary": handoff["summary"],
        "files_touched": sorted(set(handoff["files_touched"])),
        "validations_passed": handoff["validations_passed"],
        "validations_failed": handoff["validations_failed"],
        "proof_level": handoff.get("proof_level", "legacy-unknown"),
        "missing_proof_levels": handoff.get("missing_proof_levels", []),
        "contract_status_changes": handoff.get("contract_status_changes", []),
        "residual_risks": handoff.get("residual_risks", handoff.get("risks", [])),
        "recommended_next_slice": handoff["recommended_next_slice"],
        "recommended_next_reason": handoff["recommended_next_reason"],
        "repo_clean_status": handoff.get("repo_clean_status", "legacy-unknown"),
        "git_mirror_status": handoff.get("git_mirror_status", "legacy-unknown"),
        "timestamp": handoff["timestamp"],
    }


def render_previous_handoff_summary(handoff: Optional[dict[str, Any]]) -> str:
    if handoff is None:
        return "No previous handoff is available for this slice."

    return render_handoff_lines(f"Previous slice `{handoff['slice_id']}` ended with `{handoff['status']}`.", handoff)


def previous_attempt_section(found: Optional[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """The bundle's section for the slice's own last attempt, from its (token, handoff): nothing for a slice never run before."""
    if found is None:
        return {}
    token, handoff = found
    attempt = compact_handoff(handoff)
    assert attempt is not None
    return {"previous_attempt": attempt, "previous_attempt_summary": render_previous_attempt_summary(attempt, token)}


# What a done attempt means when its slice is run again: the supervisor didn't accept the run, its work didn't
# land (lane recovery queues such a slice again), or a person queued it again, so the runner must not take the
# work as present.
DONE_ATTEMPT_NOTE = (
    "That run reported `done`, but the slice is queued again: the supervisor didn't accept the run, its work "
    "didn't land, or a person queued the slice again. Don't assume its changes are in your tree; check what is "
    "there before you build on them."
)


def render_previous_attempt_summary(attempt: dict[str, Any], started: str) -> str:
    """*attempt*, the compact handoff, from the run whose handoff the supervisor named with the token *started*.

    The token, not the runner-written ``timestamp``, names the run. The handoff need not be from the slice's
    last run: a later one may have left none.
    """
    headline = f"The latest handoff this slice left, from the run started at `{started}`, reported `{attempt['status']}`."
    notes = [DONE_ATTEMPT_NOTE] if attempt["status"] == "done" else []
    return render_handoff_lines(headline, attempt, notes)


def render_handoff_lines(headline: str, handoff: dict[str, Any], notes: Sequence[str] = ()) -> str:
    """*headline*, then *notes*, then each non-empty field of the compact *handoff*, one bullet each."""
    parts = [headline, *notes, handoff["summary"]]

    if handoff["files_touched"]:
        parts.append("Files touched: " + ", ".join(f"`{path}`" for path in handoff["files_touched"]))
    if handoff["validations_passed"]:
        parts.append("Validations passed: " + ", ".join(f"`{command}`" for command in handoff["validations_passed"]))
    if handoff["validations_failed"]:
        parts.append("Validations failed: " + ", ".join(f"`{command}`" for command in handoff["validations_failed"]))
    if handoff["proof_level"]:
        parts.append(f"Proof level: `{handoff['proof_level']}`")
    if handoff["missing_proof_levels"]:
        parts.append("Missing proof levels: " + ", ".join(f"`{level}`" for level in handoff["missing_proof_levels"]))
    if handoff["contract_status_changes"]:
        parts.append(
            "Contract status changes: "
            + "; ".join(render_contract_status_change(change) for change in handoff["contract_status_changes"])
        )
    if handoff["residual_risks"]:
        parts.append("Residual risks: " + "; ".join(handoff["residual_risks"]))
    if handoff["repo_clean_status"]:
        parts.append(f"Repo clean status: `{handoff['repo_clean_status']}`")
    if handoff["git_mirror_status"]:
        parts.append(f"Git mirror status: `{handoff['git_mirror_status']}`")
    if handoff["recommended_next_slice"]:
        parts.append(
            f"Recommended next slice: `{handoff['recommended_next_slice']}` because {handoff['recommended_next_reason']}"
        )

    return "\n".join(f"- {part}" for part in parts)


def render_contract_status_change(change: dict[str, Any]) -> str:
    contract = change.get("contract", "unknown contract")
    before = change.get("before", "unknown")
    after = change.get("after", "unknown")
    proof = change.get("proof", [])
    proof_text = ", ".join(f"`{item}`" for item in proof) if proof else "`no proof listed`"
    return f"{contract}: {before} -> {after} ({proof_text})"


def find_previous_handoff(
    queue_data: dict[str, Any],
    slice_record: dict[str, Any],
    handoff_dir: Path,
    handoffs: Optional[policy.HandoffIndex] = None,
) -> Optional[dict[str, Any]]:
    """The latest handoff of the slice's dependencies, else of the nearest earlier slice; never the slice's own.

    A caller that already built *handoffs* from *handoff_dir* passes it, so the directory is read once.
    """
    # One read of the directory serves every slice tried below.
    if handoffs is None:
        handoffs = policy.HandoffIndex(handoff_dir)
    dependency_ids = list(reversed(slice_record["depends_on"]))
    for dependency_id in dependency_ids:
        handoff = handoffs.latest(dependency_id)
        if handoff is not None:
            return handoff

    slices = queue_data["slices"]
    current_index = next(index for index, record in enumerate(slices) if record["slice_id"] == slice_record["slice_id"])
    for index in range(current_index - 1, -1, -1):
        previous_id = slices[index]["slice_id"]
        handoff = handoffs.latest(previous_id)
        if handoff is not None:
            return handoff
    return None


def resolve_document_specs(slice_record: dict[str, Any], repo_root: Path) -> list[tuple[str, str]]:
    specs = list(CORE_DOCS)
    specs.extend(DOMAIN_DOCS.get(slice_record["domain"], []))
    if slice_record["domain"] not in DOMAIN_DOCS:
        domain_index = "docs/product/domain-index.md"
        if (repo_root / domain_index).exists():
            specs.append((domain_index, "owner lookup"))
    specs.extend(slice_scoped_doc_specs(slice_record, repo_root))

    fallback_domain_doc = f"docs/product/domains/{slice_record['domain']}.md"
    if (repo_root / fallback_domain_doc).exists():
        specs.append((fallback_domain_doc, "domain-specific contract"))

    unique_specs: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for path, reason in specs:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        unique_specs.append((path, reason))
    return unique_specs


def slice_scoped_doc_specs(slice_record: dict[str, Any], repo_root: Path) -> list[tuple[str, str]]:
    specs: list[tuple[str, str]] = []
    for allowed_path in slice_record["allowed_paths"]:
        if allowed_path.startswith("SecondBrain/"):
            continue
        if allowed_path.endswith(".md") and (repo_root / allowed_path).exists():
            specs.append((allowed_path, "slice-scoped maintained doc"))
        elif allowed_path in {"README.md", "AGENTS.md"} and (repo_root / allowed_path).exists():
            specs.append((allowed_path, "slice-scoped maintained doc"))
    return specs


def load_documents(repo_root: Path, document_specs: list[tuple[str, str]], max_doc_chars: int) -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    for relative_path, reason in document_specs:
        full_path = repo_root / relative_path
        if not full_path.exists():
            continue
        excerpt, truncated = compact_document_excerpt(full_path.read_text(encoding="utf-8"), max_doc_chars=max_doc_chars)
        documents.append({"path": relative_path, "reason": reason, "truncated": truncated, "excerpt": excerpt})
    return documents


def compact_document_excerpt(text: str, max_doc_chars: int) -> tuple[str, bool]:
    normalized = "\n".join(line.rstrip() for line in text.splitlines()).strip()
    if len(normalized) <= max_doc_chars:
        return normalized, False
    return normalized[:max_doc_chars].rstrip() + "\n...[truncated]\n", True


def git_output(repo_root: Path, command: list[str]) -> str:
    result = subprocess.run(command, cwd=repo_root, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    repo_root: Optional[Path] = None,
    now: Callable[[], datetime] = memory.utc_now,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    args = parse_args(argv)
    repo_root = REPO_ROOT if repo_root is None else repo_root
    queue_path = repo_root / args.queue
    handoff_dir = repo_root / args.handoff_dir
    bundle = build_context_bundle(
        repo_root=repo_root,
        queue_path=queue_path,
        handoff_dir=handoff_dir,
        slice_id=args.slice_id,
        max_doc_chars=args.max_doc_chars,
        memory_config=memory.load_config(repo_root / args.memory_config) if args.memory_config else None,
        memory_project=args.memory_project,
        now=now,
        environ=environ,
    )

    payload = json.dumps(bundle, indent=2, ensure_ascii=False)
    if args.output:
        output_path = repo_root / args.output
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(payload + "\n", encoding="utf-8")
        print(output_path)
        return 0

    print(payload)
    return 0


def _cli_entry(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return main(argv)
    except policy.ConfigError as error:
        print(f"stop: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_cli_entry())
