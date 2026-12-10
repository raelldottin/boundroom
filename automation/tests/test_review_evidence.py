import json

import pytest

from Tools.review_evidence import main


@pytest.fixture
def evidence(tmp_path):
    policy = dict(
        version="review/v1",
        repository_id=1,
        default_branch="main",
        human_owner_ids=[2],
        required_checks={"tests": 5},
        trusted_workflow_sha256="f" * 64,
    )
    packet = dict(
        version="review/v1",
        repository_id=1,
        base="main",
        pull_request=1,
        head="a" * 40,
        author_id=3,
        last_pusher_id=4,
        approver_id=2,
        approved_head="a" * 40,
        review="APPROVED",
        review_current=True,
        rules_enforced_without_bypass=True,
        untrusted_code_has_write_or_secret_access=False,
        workflow_sha256="f" * 64,
        evidence_sha256="b" * 64,
        checks=[dict(name="tests", app_id=5, head="a" * 40, conclusion="success")],
    )
    paths = [tmp_path / "policy", tmp_path / "packet"]
    paths[0].write_text(json.dumps(policy))
    return [str(path) for path in paths], paths[1], packet


def test_review_packet(evidence, capsys):
    args, path, packet = evidence
    assert main(["--schema"]) == 0
    assert set(json.loads(capsys.readouterr().out)) == {"policy", "packet"}
    assert main(args) == 2
    path.write_text(json.dumps(packet))
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "offline consistency only"
    path.write_text('{"version":"other",' + json.dumps(packet)[1:])
    assert main(args) == 2


@pytest.mark.parametrize(
    "change",
    [
        dict(pull_request=None),
        dict(review=None),
        dict(review="DISMISSED"),
        dict(review_current=False),
        dict(author_id=2),
        dict(last_pusher_id=2),
        dict(approver_id=9),
        dict(base="fork"),
        dict(repository_id=99),
        dict(approved_head="c" * 40),
        dict(checks=[]),
        dict(workflow_sha256="c" * 64),
        dict(rules_enforced_without_bypass=False),
        dict(untrusted_code_has_write_or_secret_access=True),
        dict(review_current="false"),
    ],
)
def test_refuse_bypass(evidence, change):
    args, path, packet = evidence
    path.write_text(json.dumps({**packet, **change}))
    assert main(args) != 0


@pytest.mark.parametrize("change", [dict(conclusion="skipped"), dict(app_id=6), dict(head="d" * 40), dict(name="other"), {}])
def test_refuse_untrusted_or_duplicate_check(evidence, change):
    args, path, packet = evidence
    if change:
        packet["checks"][0].update(change)
    else:
        packet["checks"] *= 2
    path.write_text(json.dumps(packet))
    assert main(args) != 0
