"""Offline RA-EXP-002 v1 analysis of independently reviewed, de-identified score receipts."""

from __future__ import annotations

import json
import math
import random
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

BLOCK = "No verified persistent continuation across the three isolated phase launches. F is delegation."
EXCLUSIONS = {
    "provider_unavailable",
    "provider_degraded",
    "invalid_treatment",
    "timeout",
    "missing_artifact",
    "weekly_quota_exhausted",
}
METRICS = ("resolved", "near_resolved", "pass_fraction", "branch_macro", "seconds", "sessions", "tokens", "usd")


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid or inconsistent paired study receipt")


def digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def interval(values: list[float]) -> list[float]:
    # Each value is one instance mean across repeats. Keep both arms together.
    rng = random.Random(172)
    draws = sorted(statistics.fmean(rng.choices(values, k=len(values))) for _ in range(10000))
    return [draws[249], draws[9749]]


def scores(row: dict) -> dict:
    passed, total = row["passed"], row["total"]
    require(type(passed) is int and type(total) is int and 0 <= passed <= total and total > 0)
    fraction = passed / total
    result = dict(resolved=int(passed == total), near_resolved=int(fraction >= 0.95), pass_fraction=fraction)
    for key in ("branch_macro", "seconds", "sessions", "tokens", "usd"):
        value = row[key]
        if value is None and key in ("tokens", "usd", "branch_macro"):
            result[key] = None
            continue
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0)
        require(key != "branch_macro" or value <= 1)
        require(key not in ("sessions", "tokens") or type(value) is int)
        require(key != "sessions" or value == 1)
        result[key] = value
    return result


def analyze(data: dict) -> dict:
    instances, repeats, pin = data["instances"], data["repeats"], data["controls_sha256"]
    require(data["version"] == "RA-EXP-002/v1" and digest(pin))
    require(isinstance(instances, list) and 0 < len(instances) <= 10000 and all(digest(i) for i in instances))
    require(len(set(instances)) == len(instances) and type(repeats) is int and 1 <= repeats <= 1000)
    rows: dict[tuple[str, int, str], dict] = {}
    excluded: Counter[str] = Counter()
    cohort = set(instances)
    receipts: set[str] = set()
    require(isinstance(data["cells"], list))
    for row in data["cells"]:
        i, r, lane = row["instance"], row["repeat"], row["lane"]
        require(i in cohort and type(r) is int and 1 <= r <= repeats and lane in ("A", "B"))
        key = (i, r, lane)
        require(key not in rows and row["controls_sha256"] == pin and digest(row["receipt_sha256"]))
        require(row["receipt_sha256"] not in receipts)
        receipts.add(row["receipt_sha256"])
        require(row["status"] in EXCLUSIONS or row["status"] == "valid")
        if row["status"] != "valid":
            excluded[row["status"]] += 1
        rows[key] = row
    expected = 2 * len(instances) * repeats
    if expected != len(rows):
        excluded["missing_cell"] = expected - len(rows)
    result: dict = {
        "version": data["version"],
        "controls_sha256": pin,
        "instances": len(instances),
        "repeats": repeats,
        "expected_cells": expected,
        "observed_cells": len(rows),
        "receipt_sha256": sorted(receipts),
        "exclusions": dict(excluded),
        "C - persistent": {"status": "blocked", "reason": BLOCK},
    }
    if excluded:
        result["B - A"] = {"status": "blocked"}
        return result
    values = {key: scores(row) for key, row in rows.items()}
    for i in instances:
        for r in range(1, repeats + 1):
            require(rows[i, r, "A"]["total"] == rows[i, r, "B"]["total"])
    metrics: dict[str, dict] = {}
    for metric in METRICS:
        if any(row[metric] is None for row in values.values()):
            continue
        means = {
            lane: [statistics.fmean(values[i, r, lane][metric] for r in range(1, repeats + 1)) for i in instances]
            for lane in ("A", "B")
        }
        differences = [b - a for a, b in zip(means["A"], means["B"])]
        metrics[metric] = {
            "A": statistics.fmean(means["A"]),
            "B": statistics.fmean(means["B"]),
            "delta": statistics.fmean(differences),
            "per_instance": dict(zip(instances, differences)),
            "interval95": interval(differences) if len(instances) > 1 else None,
            "sample_variance": statistics.variance(differences) if len(instances) > 1 else None,
        }
    descriptive = repeats < 3 or len(instances) < 2
    bounds = metrics["resolved"]["interval95"]
    conclusion = "inconclusive"
    if not descriptive and bounds:
        if bounds[0] > 0:
            conclusion = "better"
        elif bounds[1] < 0:
            conclusion = "worse"
    disagreement = None
    if "branch_macro" in metrics:
        a, b = metrics["pass_fraction"]["delta"], metrics["branch_macro"]["delta"]
        disagreement = (a > 0) - (a < 0) != (b > 0) - (b < 0)
    result["B - A"] = {
        "status": "descriptive" if descriptive else "paired",
        "metrics": metrics,
        "weighting_disagreement": disagreement,
        "resolve_conclusion": conclusion,
    }
    return result


def unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python Tools/paired_effects.py reviewed-receipts.json", file=sys.stderr)
        sys.exit(1)
    try:
        report = analyze(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"), object_pairs_hook=unique))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        print("Invalid study input. Check the v1 protocol and receipt pins.", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(report, indent=2, allow_nan=False))
    if report["B - A"]["status"] == "blocked":
        sys.exit(2)
    sys.exit(0)
