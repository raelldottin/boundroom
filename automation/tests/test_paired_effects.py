import pytest

from Tools.paired_effects import analyze, unique


def study():
    ids = ["a" * 64, "b" * 64]
    pin = "c" * 64
    return dict(
        version="RA-EXP-002/v1",
        instances=ids,
        repeats=3,
        controls_sha256=pin,
        cells=[
            dict(
                instance=i,
                repeat=r,
                lane=lane,
                controls_sha256=pin,
                receipt_sha256=f"{index:064x}",
                status="valid",
                passed=100 if lane == "B" else 95,
                total=100,
                branch_macro=1 if lane == "B" else 0.94,
                seconds=20,
                sessions=1,
                tokens=None,
                usd=None,
            )
            for index, (i, r, lane) in enumerate((i, r, lane) for i in ids for r in range(1, 4) for lane in ("A", "B"))
        ],
    )


def test_paired_instance_bootstrap_and_blocked_control():
    data = study()
    result = analyze(data)
    assert result["C - persistent"]["status"] == "blocked"
    effect = result["B - A"]
    assert effect["resolve_conclusion"] == "better"
    assert effect["metrics"]["resolved"]["interval95"] == [1, 1]
    assert effect["metrics"]["near_resolved"]["delta"] == 0
    assert "usd" not in effect["metrics"]
    data["cells"][1]["passed"] = 90
    data["cells"][1]["branch_macro"] = 0.1
    changed = analyze(data)["B - A"]
    assert changed["weighting_disagreement"]
    assert changed["metrics"]["resolved"]["interval95"] == pytest.approx([2 / 3, 1])


@pytest.mark.parametrize(
    "reason",
    ["provider_unavailable", "provider_degraded", "timeout", "invalid_treatment", "missing_artifact", "weekly_quota_exhausted"],
)
def test_never_score_incomplete_pairs(reason):
    data = study()
    data["cells"].pop()
    data["cells"][0].update(status=reason, secret="do-not-print")
    result = analyze(data)
    assert result["B - A"] == {"status": "blocked"}
    assert result["exclusions"] == {reason: 1, "missing_cell": 1}
    assert "do-not-print" not in str(result)


@pytest.mark.parametrize(
    "bad",
    [
        dict(lane="F"),
        dict(controls_sha256="d" * 64),
        dict(total=101),
        dict(tokens=-1),
        dict(seconds=float("nan")),
        dict(passed=True),
        dict(status="unknown"),
        dict(repeat=0),
    ],
)
def test_refuse_mismatches(bad):
    data = study()
    data["cells"][0].update(bad)
    with pytest.raises(ValueError):
        analyze(data)


def test_duplicates_and_smoke():
    data = study()
    data["cells"].append(data["cells"][0])
    with pytest.raises(ValueError):
        analyze(data)
    with pytest.raises(ValueError):
        unique([("lane", "A"), ("lane", "B")])
    data.update(instances=data["instances"][:1], repeats=1, cells=data["cells"][:2])
    assert analyze(data)["B - A"]["resolve_conclusion"] == "inconclusive"
