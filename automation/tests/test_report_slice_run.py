"""Every report says when its slice ran, for how long, how its runner exited and what it cost.

Owlory's ``harness-run-telemetry-log`` slice wanted a run log from ``--report-file`` alone: one JSON
line per slice with a timestamp, a duration and the runner's exit code, and Claude Code's cost,
without the ``boundroom[telemetry]`` extra. Each report now has a ``slice_run`` block:

- ``started_at`` and ``finished_at``, UTC, and ``duration_seconds`` between them;
- ``runner``: ``null`` when no runner started, or its ``exit_code`` (``null`` when it never exited, as
  when it was killed at its timeout), its ``seconds``, and the ``cost_usd``, ``turns`` and
  ``result_subtype`` Claude Code reported, ``null`` from any other runner. ``result_subtype`` is how
  Claude Code ended the session: ``success``, or an ``error_*`` such as ``error_max_turns`` when
  ``BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS`` stopped it. ``restarts`` and ``stopped_sessions`` are
  ``--quiet-wait-limit``'s, ``0`` and ``[]`` without it.

The supervisor asks ``run_agent.sh`` for Claude Code's JSON result through a file of its own, reads
the cost and turns from it, and prints the result's text where Claude Code would have printed it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from automation.supervisor import run_next
from automation.tests import test_run_next_single_slice
from automation.tests.test_run_next_kanban import AGENT
from automation.tests.test_run_next_single_slice import FIRST, SECOND, statuses, supervise

consumer = test_run_next_single_slice.consumer
queue = test_run_next_single_slice.queue

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_AGENT = REPO_ROOT / "automation/supervisor/run_agent.sh"
CLAUDE_RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 1234,
    "num_turns": 3,
    "result": "Claude says the slice is done.",
    "session_id": "00000000-0000-0000-0000-000000000000",
    "total_cost_usd": 0.25,
}

# Stands in for Claude Code: writes the slice's handoff, records its arguments, and prints the JSON
# result when asked for it, or the result's text, as `claude --print` does.
FAKE_CLAUDE = """#!/usr/bin/env bash
printf '%s\\n' "$@" > {args}
{python} {agent} "$BOUNDROOM_SUPERVISOR_HANDOFF_FILE" "$BOUNDROOM_SUPERVISOR_SLICE_ID" 0
for arg in "$@"; do
  if [[ "$arg" == json ]]; then
    printf '%s\\n' {result}
    exit {exit_code}
  fi
done
printf 'Claude says the slice is done.\\n'
exit {exit_code}
"""


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def utc(value: str) -> datetime:
    assert value.endswith("Z"), value
    parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    assert parsed.tzinfo == timezone.utc
    return parsed


def assert_timed(slice_run: dict, before: datetime, after: datetime) -> None:
    started, finished = utc(slice_run["started_at"]), utc(slice_run["finished_at"])
    # Millisecond timestamps: the bounds are taken at full precision.
    assert before.replace(microsecond=before.microsecond // 1000 * 1000) <= started <= finished <= after
    assert isinstance(slice_run["duration_seconds"], float)
    assert 0 <= slice_run["duration_seconds"] <= (after - before).total_seconds() + 0.001


def agent_command(tmp_path: Path, exit_code: int) -> str:
    agent = tmp_path / "agent.py"  # the queue fixture's agent
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(agent))} {{handoff_file}} {{slice_id}} {exit_code}"


def claude_runner(tmp_path: Path, monkeypatch, result: object = CLAUDE_RESULT, exit_code: int = 0) -> tuple[str, Path]:
    """An agent command that runs run_agent.sh with a stand-in Claude Code, and the file its arguments go to."""
    args = tmp_path / "claude-args.txt"
    agent = tmp_path / "claude-agent.py"
    agent.write_text(AGENT, encoding="utf-8")
    fake = tmp_path / "claude"
    printed = result if isinstance(result, str) else json.dumps(result)
    fake.write_text(
        FAKE_CLAUDE.format(
            args=shlex.quote(str(args)),
            python=shlex.quote(sys.executable),
            agent=shlex.quote(str(agent)),
            result=shlex.quote(printed),
            exit_code=exit_code,
        ),
        encoding="utf-8",
    )
    fake.chmod(0o755)
    for name in list(os.environ):
        if name.startswith("BOUNDROOM_CLAUDE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("BOUNDROOM_AGENT_RUNNER", "claude")
    monkeypatch.setenv("BOUNDROOM_CLAUDE_BIN", str(fake))
    command = (
        f"{shlex.quote(str(RUN_AGENT))} --repo-root {{repo_root}} --prompt-file {{prompt_file}} "
        "--context-file {context_file} --handoff-file {handoff_file} --slice-id {slice_id}"
    )
    return command, args


class TestEveryReportLine:
    def test_a_done_slice_records_its_times_and_its_runners_exit(self, queue, monkeypatch, capsys, tmp_path):
        report_file = tmp_path / "reports.jsonl"
        before = datetime.now(timezone.utc)

        assert supervise(monkeypatch, "--single-slice", "--report-file", str(report_file)) == 0

        after = datetime.now(timezone.utc)
        (written,) = lines(report_file)
        assert written == json.loads(capsys.readouterr().out)  # stdout gets the same report
        slice_run = written["slice_run"]
        assert_timed(slice_run, before, after)
        runner = slice_run["runner"]
        assert set(runner) == {"exit_code", "seconds", "cost_usd", "turns", "result_subtype", "restarts", "stopped_sessions"}
        assert runner["exit_code"] == 0
        # Without --quiet-wait-limit no session is ever stopped for waiting (test_run_next_quiet_wait).
        assert (runner["restarts"], runner["stopped_sessions"]) == (0, [])
        assert 0 <= runner["seconds"] <= slice_run["duration_seconds"]
        # Not Claude Code through run_agent.sh: nothing reported a cost.
        assert (runner["cost_usd"], runner["turns"], runner["result_subtype"]) == (None, None, None)

    def test_a_failed_runner_records_its_exit_code(self, queue, monkeypatch, tmp_path):
        path, _ = queue
        report_file = tmp_path / "reports.jsonl"

        assert (
            supervise(monkeypatch, "--single-slice", "--agent-cmd", agent_command(tmp_path, 3), "--report-file", str(report_file))
            != 0
        )

        (written,) = lines(report_file)
        assert written["queue_status"] == "failed"
        assert written["slice_run"]["runner"]["exit_code"] == 3
        assert statuses(path)[FIRST] == "failed"

    def test_a_runner_killed_at_its_timeout_has_no_exit_code(self, queue, monkeypatch, tmp_path):
        path, _ = queue
        data = json.loads(path.read_text(encoding="utf-8"))
        data["policy"]["handoff_timeout_seconds"] = 1
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        consumer = path.parents[2]
        git = ["git", "-C", str(consumer), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "commit", "-q", "-am", "timeout"], check=True)
        report_file = tmp_path / "reports.jsonl"
        sleeper = f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(30)'"

        assert supervise(monkeypatch, "--single-slice", "--agent-cmd", sleeper, "--report-file", str(report_file)) != 0

        (written,) = lines(report_file)
        runner = written["slice_run"]["runner"]
        assert runner["exit_code"] is None
        assert runner["seconds"] >= 1

    def test_a_dry_run_started_no_runner(self, queue, monkeypatch, tmp_path):
        report_file = tmp_path / "reports.jsonl"
        before = datetime.now(timezone.utc)

        assert supervise(monkeypatch, "--dry-run", "--report-file", str(report_file)) == 0

        (written,) = lines(report_file)
        assert_timed(written["slice_run"], before, datetime.now(timezone.utc))
        assert written["slice_run"]["runner"] is None

    def test_each_slice_of_a_run_has_its_own_times(self, queue, monkeypatch, tmp_path):
        report_file = tmp_path / "reports.jsonl"

        assert supervise(monkeypatch, "--report-file", str(report_file)) == 0

        first, second = lines(report_file)
        assert [first["slice_id"], second["slice_id"]] == [FIRST, SECOND]
        assert utc(first["slice_run"]["finished_at"]) <= utc(second["slice_run"]["started_at"])


class TestClaudeCodesCost:
    def test_run_agent_asks_claude_for_json_and_the_report_carries_its_cost(self, queue, monkeypatch, capfd, tmp_path):
        command, args = claude_runner(tmp_path, monkeypatch)
        report_file = tmp_path / "reports.jsonl"

        assert supervise(monkeypatch, "--single-slice", "--agent-cmd", command, "--report-file", str(report_file)) == 0

        argv = args.read_text(encoding="utf-8").split("\n")
        assert argv[argv.index("--output-format") + 1] == "json"
        (written,) = lines(report_file)
        assert written["slice_run"]["runner"] | {"seconds": 0} == {
            "exit_code": 0,
            "seconds": 0,
            "cost_usd": 0.25,
            "turns": 3,
            "result_subtype": "success",
            "restarts": 0,
            "stopped_sessions": [],
        }
        out = capfd.readouterr().out
        # Claude Code's text, where it would have printed it, and not the JSON it was asked for.
        assert "Claude says the slice is done.\n" in out
        assert '"total_cost_usd"' not in out

    def test_a_failed_claude_session_still_reports_its_cost(self, queue, monkeypatch, tmp_path):
        result = CLAUDE_RESULT | {"subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 5.01}
        command, _ = claude_runner(tmp_path, monkeypatch, result=result, exit_code=1)
        report_file = tmp_path / "reports.jsonl"

        assert supervise(monkeypatch, "--single-slice", "--agent-cmd", command, "--report-file", str(report_file)) != 0

        (written,) = lines(report_file)
        runner = written["slice_run"]["runner"]
        assert (runner["exit_code"], runner["cost_usd"], runner["turns"]) == (1, 5.01, 3)
        assert runner["result_subtype"] == "error_max_budget_usd"

    def test_a_session_the_turn_cap_stopped_says_so_in_its_report(self, queue, monkeypatch, capfd, tmp_path):
        """Claude Code's result for a session that reached --max-turns has no text, only its subtype and errors."""
        path, _ = queue
        result = {k: v for k, v in CLAUDE_RESULT.items() if k != "result"} | {
            "subtype": "error_max_turns",
            "is_error": True,
            "num_turns": 40,
            "total_cost_usd": 1.75,
            "errors": ["Reached maximum number of turns (40)"],
        }
        command, args = claude_runner(tmp_path, monkeypatch, result=result, exit_code=1)
        monkeypatch.setenv("BOUNDROOM_CLAUDE_RUNNER_MAX_TURNS", "40")
        report_file = tmp_path / "reports.jsonl"

        assert supervise(monkeypatch, "--single-slice", "--agent-cmd", command, "--report-file", str(report_file)) == 1

        argv = args.read_text(encoding="utf-8").split("\n")
        assert argv[argv.index("--max-turns") + 1] == "40"
        (written,) = lines(report_file)
        runner = written["slice_run"]["runner"]
        assert (runner["exit_code"], runner["turns"], runner["cost_usd"]) == (1, 40, 1.75)
        assert runner["result_subtype"] == "error_max_turns"
        assert written["queue_status"] == "failed"
        # Bounded data only in the reason: the subtype and the turns, never Claude Code's own error text.
        assert written["reason"] == (
            f"Agent command exited with code 1 for slice {FIRST}. Claude Code stopped with error_max_turns after 40 turns."
        )
        assert statuses(path)[FIRST] == "failed"
        # Where Claude Code's text would have been, what it said instead, errors included.
        assert (
            "Claude Code stopped with error_max_turns after 40 turns. It said: Reached maximum number of turns (40)\n"
            in capfd.readouterr().out
        )

    def test_output_that_is_not_a_json_result_is_printed_as_it_came_and_costs_nothing(self, queue, monkeypatch, capfd, tmp_path):
        command, _ = claude_runner(tmp_path, monkeypatch, result="Error: something went wrong")
        report_file = tmp_path / "reports.jsonl"

        supervise(monkeypatch, "--single-slice", "--agent-cmd", command, "--report-file", str(report_file))

        (written,) = lines(report_file)
        assert (written["slice_run"]["runner"]["cost_usd"], written["slice_run"]["runner"]["turns"]) == (None, None)
        assert "Error: something went wrong\n" in capfd.readouterr().out

    @pytest.mark.parametrize(
        ("fields", "exit_code", "printed"),
        [
            ({"result": "done x\ud800y"}, 0, "done x?y\n"),
            ({"subtype": "error_max_turns", "errors": ["a\ud800b"], "result": None}, 1,
             "Claude Code stopped with error_max_turns after 3 turns. It said: a b\n"),
        ],
        ids=["result-text", "errors"],
    )  # fmt: skip
    def test_a_lone_surrogate_in_the_result_does_not_stop_the_supervisor(
        self, queue, monkeypatch, tmp_path, fields, exit_code, printed
    ):
        """In a process of its own, so stdout is a real stream that refuses what UTF-8 can't encode."""
        command, _ = claude_runner(tmp_path, monkeypatch, result=CLAUDE_RESULT | fields, exit_code=exit_code)
        report_file = tmp_path / "reports.jsonl"
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        env["PYTHONPATH"] = str(REPO_ROOT)
        # run_next, pointed at the consumer as the queue fixture points the in-process one.
        entry = (
            "import sys; from pathlib import Path; from automation.supervisor import run_next; "
            "run_next.REPO_ROOT = Path(sys.argv[1]); sys.argv = ['run_next', *sys.argv[2:]]; sys.exit(run_next._cli_entry())"
        )

        completed = subprocess.run(
            [sys.executable, "-c", entry, str(run_next.REPO_ROOT), "--single-slice",
             "--agent-cmd", command, "--report-file", str(report_file)],
            capture_output=True, env=env, cwd=REPO_ROOT,
        )  # fmt: skip

        assert completed.returncode == exit_code, completed.stderr.decode("utf-8", "replace")
        (written,) = lines(report_file)
        runner = written["slice_run"]["runner"]
        subtype = fields.get("subtype", "success")
        assert (runner["exit_code"], runner["turns"], runner["cost_usd"], runner["result_subtype"]) == (
            exit_code,
            3,
            0.25,
            subtype,
        )
        assert "Supervisor error" not in written.get("reason", "")
        assert printed.encode("utf-8") in completed.stdout

    def test_run_agent_by_hand_keeps_claudes_text_output(self, tmp_path, monkeypatch):
        """Outside the supervisor there is no result file, so Claude Code prints as it always did."""
        _, args = claude_runner(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (tmp_path / "prompt.md").write_text("prompt", encoding="utf-8")
        (tmp_path / "context.json").write_text("{}", encoding="utf-8")

        result = subprocess.run(
            [str(RUN_AGENT), "--repo-root", str(repo), "--prompt-file", str(tmp_path / "prompt.md"),
             "--context-file", str(tmp_path / "context.json"), "--handoff-file", str(tmp_path / "handoff.json"),
             "--slice-id", "S-1"],
            capture_output=True, text=True, check=True,
        )  # fmt: skip

        assert "--output-format" not in args.read_text(encoding="utf-8").split("\n")
        assert result.stdout == "Claude says the slice is done.\n"


class TestReadingTheResult:
    @pytest.mark.parametrize(
        ("text", "cost", "turns", "printed"),
        [
            (json.dumps(CLAUDE_RESULT), 0.25, 3, "Claude says the slice is done.\n"),
            (json.dumps(CLAUDE_RESULT | {"total_cost_usd": 0}), 0.0, 3, "Claude says the slice is done.\n"),
            (
                json.dumps(CLAUDE_RESULT | {"total_cost_usd": "0.25", "num_turns": "3"}),
                None,
                None,
                "Claude says the slice is done.\n",
            ),
            (
                json.dumps(CLAUDE_RESULT | {"total_cost_usd": True, "num_turns": False}),
                None,
                None,
                "Claude says the slice is done.\n",
            ),
            (json.dumps(CLAUDE_RESULT | {"total_cost_usd": -1, "num_turns": -1}), None, None, "Claude says the slice is done.\n"),
            (json.dumps(CLAUDE_RESULT | {"num_turns": 2.5}), 0.25, None, "Claude says the slice is done.\n"),
            (json.dumps({k: v for k, v in CLAUDE_RESULT.items() if k != "result"}), 0.25, 3, ""),
            (json.dumps(CLAUDE_RESULT | {"result": "no newline at the end\n"}), 0.25, 3, "no newline at the end\n"),
            (json.dumps([1, 2]), None, None, "[1, 2]"),
            ("not json at all\n", None, None, "not json at all\n"),
            ("", None, None, ""),
        ],
        ids=[
            "a-result",
            "a-free-session",
            "numbers-as-strings",
            "booleans",
            "negative",
            "fractional-turns",
            "no-text",
            "text-ending-in-a-newline",
            "not-an-object",
            "not-json",
            "empty",
        ],
    )
    def test_only_a_json_object_with_numbers_gives_a_cost_and_turns(self, text, cost, turns, printed):
        result = run_next.read_runner_result(text)

        assert (result.cost_usd, result.turns, result.printed) == (cost, turns, printed)

    @pytest.mark.parametrize(
        ("fields", "subtype", "printed"),
        [
            ({}, "success", "Claude says the slice is done.\n"),
            ({"subtype": 3}, None, "Claude says the slice is done.\n"),
            (
                {"subtype": "error_max_turns", "num_turns": 7, "errors": ["Reached maximum number of turns (7)"], "result": None},
                "error_max_turns",
                "Claude Code stopped with error_max_turns after 7 turns. It said: Reached maximum number of turns (7)\n",
            ),
            ({"subtype": "error_max_turns", "num_turns": 1, "result": None}, "error_max_turns",
             "Claude Code stopped with error_max_turns after 1 turn.\n"),
            ({"subtype": "error_max_turns", "num_turns": "7", "errors": "not a list", "result": None}, "error_max_turns",
             "Claude Code stopped with error_max_turns.\n"),
            ({"subtype": "error_during_execution", "errors": ["a", 2, "b"], "result": None}, "error_during_execution",
             "Claude Code stopped with error_during_execution after 3 turns. It said: a; b\n"),
            ({"subtype": "error_max_turns", "result": "its own text"}, "error_max_turns", "its own text\n"),
            # Not shaped like a subtype: it isn't recorded, so it can't carry text into a report.
            ({"subtype": "error_x\n/Users/someone/secret", "result": None}, None, ""),
            ({"subtype": "error_" + "x" * 80, "result": None}, None, ""),
            # Only success, or error_ and a name: Claude Code documents success, error_max_turns,
            # error_during_execution, error_max_budget_usd and error_max_structured_output_retries.
            ({"subtype": "error_" + "x" * 40, "result": None}, "error_" + "x" * 40,
             "Claude Code stopped with error_" + "x" * 40 + " after 3 turns.\n"),
            ({"subtype": "error_" + "x" * 41, "result": None}, None, ""),
            ({"subtype": "error_max_structured_output_retries"}, "error_max_structured_output_retries",
             "Claude says the slice is done.\n"),
            ({"subtype": "anything_else"}, None, "Claude says the slice is done.\n"),
            ({"subtype": "error_"}, None, "Claude says the slice is done.\n"),
            ({"subtype": "error_turns2"}, None, "Claude says the slice is done.\n"),
        ],
        ids=["success", "not-a-string", "max-turns", "one-turn", "malformed", "errors-not-strings", "text-wins",
             "subtype-with-a-path", "subtype-too-long", "forty-letters", "forty-one-letters", "documented",
             "neither-success-nor-error", "bare-error", "a-digit"],
    )  # fmt: skip
    def test_the_subtype_is_recorded_and_an_error_without_text_is_described(self, fields, subtype, printed):
        result = run_next.read_runner_result(json.dumps(CLAUDE_RESULT | fields))

        assert (result.subtype, result.printed) == (subtype, printed)

    def test_the_sentence_for_a_report_holds_no_error_text_and_the_printed_line_is_clipped(self):
        said = "Request timed out.\n" + "/Users/someone/private/" + "y" * 5000
        result = run_next.read_runner_result(
            json.dumps(CLAUDE_RESULT | {"subtype": "error_during_execution", "num_turns": 2, "errors": [said], "result": None})
        )

        assert result.ended_with_error == "Claude Code stopped with error_during_execution after 2 turns."
        assert result.printed.startswith(result.ended_with_error + " It said: Request timed out. /Users/someone/")
        assert result.printed.endswith("\u2026\n") and result.printed.count("\n") == 1
        assert len(result.printed) <= len(result.ended_with_error) + len(" It said: ") + run_next.RUNNER_ERRORS_PRINTED + 2

    def test_control_characters_never_reach_the_printed_errors(self):
        said = "\x1b[31mred\x1b[0m \u202egnp.exe\u202c\u2066 done\x07\x00 \x9b31mX\x1b]0;title\x07 \u200bend\x7f"
        result = run_next.read_runner_result(
            json.dumps(CLAUDE_RESULT | {"subtype": "error_during_execution", "errors": [said], "result": None})
        )

        assert (
            result.printed == "Claude Code stopped with error_during_execution after 3 turns. It said: red gnp.exe done X end\n"
        )

    @pytest.mark.parametrize(
        ("fields", "printed"),
        [
            ({"result": "x\ud800y"}, "x?y\n"),
            ({"subtype": "error_max_turns", "errors": ["a\udfffb"], "result": None},
             "Claude Code stopped with error_max_turns after 3 turns. It said: a b\n"),
        ],
        ids=["result-text", "errors"],
    )  # fmt: skip
    def test_a_lone_surrogate_is_printable(self, fields, printed):
        result = run_next.read_runner_result(json.dumps(CLAUDE_RESULT | fields))

        assert result.printed == printed
        result.printed.encode("utf-8")

    @pytest.mark.parametrize(
        ("value", "turns", "cost"),
        [
            (10**9, 10**9, float(10**9)),
            (10**9 + 1, None, None),
            (10**24, None, None),
            (10**399, None, None),
        ],
        ids=["a-billion", "above-a-billion", "25-digits", "400-digits"],
    )
    def test_a_count_too_big_to_be_real_is_none(self, value, turns, cost):
        result = run_next.read_runner_result(json.dumps(CLAUDE_RESULT | {"num_turns": value, "total_cost_usd": value}))

        assert (result.turns, result.cost_usd) == (turns, cost)

    @pytest.mark.parametrize("value", ["NaN", "Infinity", "1e999"])
    def test_a_cost_that_is_not_finite_is_none(self, value):
        result = run_next.read_runner_result('{"total_cost_usd": ' + value + ', "num_turns": 1}')

        assert result.cost_usd is None
        assert not (isinstance(result.cost_usd, float) and math.isnan(result.cost_usd))


class TestTheDecisionDigest:
    def test_the_digest_the_decision_span_records_covers_slice_run(self):
        """The span joins to the report as printed, slice_run included (test_telemetry_spans.py)."""
        from automation.tests.test_run_next_core import decision, record, report_kwargs

        slice_run = {"started_at": "t0", "finished_at": "t1", "duration_seconds": 1.0, "runner": None}
        kwargs = {k: v for k, v in report_kwargs().items() if k != "slice_record"}
        verdict = run_next.judge_step(record("s1"), decision(), **kwargs, slice_run=slice_run)
        without = run_next.judge_step(record("s1"), decision(), **kwargs)

        assert verdict.report == without.report | {"slice_run": slice_run}
        assert verdict.report_sha256 == hashlib.sha256(json.dumps(verdict.report, sort_keys=True).encode("utf-8")).hexdigest()
