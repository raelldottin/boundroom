"""Check a consumer review packet against a separately supplied trusted policy. Never authorizes a write."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Name = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
Actor = Annotated[int, Field(gt=0)]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Policy(Record):
    version: Literal["review/v1"]
    repository_id: Actor
    default_branch: Name
    human_owner_ids: list[Actor] = Field(min_length=1)
    required_checks: dict[Name, Actor] = Field(min_length=1)
    trusted_workflow_sha256: Digest


class Check(Record):
    name: Name
    app_id: Actor
    head: Sha
    conclusion: Literal["success"]


class Packet(Record):
    version: Literal["review/v1"]
    repository_id: Actor
    base: Name
    pull_request: int = Field(gt=0)
    head: Sha
    author_id: Actor
    last_pusher_id: Actor
    approver_id: Actor
    approved_head: Sha
    review: Literal["APPROVED"]
    review_current: bool
    rules_enforced_without_bypass: bool
    untrusted_code_has_write_or_secret_access: bool
    workflow_sha256: Digest
    evidence_sha256: Digest
    checks: list[Check]


def findings(policy: Policy, packet: Packet) -> list[str]:
    errors = []
    if packet.repository_id != policy.repository_id or packet.base != policy.default_branch:
        errors.append("wrong target")
    if not packet.rules_enforced_without_bypass:
        errors.append("branch protection or bypass")
    if packet.approver_id not in policy.human_owner_ids or packet.approver_id in (packet.author_id, packet.last_pusher_id):
        errors.append("independent human owner required")
    if not packet.review_current or packet.approved_head != packet.head:
        errors.append("stale approval")
    if packet.untrusted_code_has_write_or_secret_access:
        errors.append("privileged untrusted code")
    if packet.workflow_sha256 != policy.trusted_workflow_sha256:
        errors.append("workflow change requires separate review")
    names = [check.name for check in packet.checks]
    if len(names) != len(set(names)) or set(names) != set(policy.required_checks):
        errors.append("missing, extra or duplicate required check")
    if any(c.head != packet.head or policy.required_checks.get(c.name) != c.app_id for c in packet.checks):
        errors.append("wrong check head or producer")
    return errors


def distinct(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def main(args: list[str]) -> int:
    if args == ["--schema"]:
        print(json.dumps({"policy": Policy.model_json_schema(), "packet": Packet.model_json_schema()}, indent=2))
        return 0
    if len(args) != 2:
        print("Usage: review_evidence.py --schema | trusted-policy.json review-packet.json", file=sys.stderr)
        return 2
    try:
        policy, packet = [json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=distinct) for path in args]
        errors = findings(Policy.model_validate(policy), Packet.model_validate(packet))
    except (ValueError, OSError):
        print("Invalid or unreadable review evidence", file=sys.stderr)
        return 2
    print(json.dumps({"consistent": not errors, "findings": errors, "scope": "offline consistency only"}))
    if errors:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
