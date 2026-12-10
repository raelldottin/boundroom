# Consumer change and release policy template (v1)

Use this template in a consumer-owned policy pull request. Preserve the consumer's existing instructions, lock and deployment configuration. Pin the source to a Boundroom release or full commit SHA. Record the repository ID and designated owners in the review packet.

## Consumer AGENTS.md entry

Replace the example path with the consumer's reviewed policy path.

```markdown
Follow [the change and release policy](docs/release-policy.md) for required checks,
approval, promotion and recovery. Before merging, verify the current pull request
head, required checks and independent human approval. Before promoting, verify
the approved source and the artifact digest at the destination.
```

## Consumer policy record

| Field | Evidence to enter |
| --- | --- |
| Scope and ownership | Repository ID, default branch, code owners, release owner, deployment environment and Boundroom source pin |
| Change approval | Enforced rules for the affected branch, required check names and producer IDs, stale-review handling and who can bypass each rule |
| Build and qualification | Pinned toolchain, commands used by required checks, target platforms and retained results for the reviewed SHA |
| Promotion | Artifact digest or platform build identifier, source SHA, workflow and actor, approval record and destination readback |
| Recovery | Known-good version, rollback or fix-forward action, responsible operator and health evidence after recovery |

Select the platform entry in the [release adapter matrix](../architecture/agentic-gitops-sdlc-standard.md). For Apple, retain the archive identity, build number and App Store Connect status. For Python packages, retain the wheel or sdist digest and verify the published file. For Django deployments, verify the running image digest and migration compatibility. For a Compose, Chef or Terraform deployment, retain the reviewed configuration revision, execution receipt and observed service state. Claim pull-based GitOps only where a reconciler observes drift and restores declared state.

## First adoption review

1. Compare the proposed record to the host's live branch and environment controls. Record missing controls and their owners.
2. Use the `review/v1` schema from `uv run python Tools/review_evidence.py --schema` in the pinned Boundroom checkout to check a retained review packet. Verify the original evidence independently.
3. Record a clean run and refusal evidence for stale approval, missing checks and unauthorized promotion. Keep secrets and private evidence in the consumer's approved evidence store.
4. Have the consumer owner review adoption and any changes to controls separately. Track adoption, lead time, change failures and restoration time from actual observations.
