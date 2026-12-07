from __future__ import annotations

import dataclasses
import io
import json
import os
import shlex
import shutil
import tarfile
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path
from typing import Any, Mapping, Optional

from automation.benchmark import judge as judge_module
from automation.benchmark import lanes as lanes_module
from automation.benchmark import run as run_module
from automation.benchmark.adapter import SupervisorAgentAdapter
from automation.benchmark.evalrunner import RecordedEvalRunner
from automation.benchmark.instances import TaskSpec
from automation.benchmark.judge import Judge, StopGate, parse_verdict
from automation.benchmark.scoring import InstanceScore
from automation.benchmark.strategies import build_strategy
from automation.tests.test_benchmark_lanes import FakeAgent

REPO_ROOT = Path(__file__).resolve().parents[2]
TASK = TaskSpec("owner__proj.abc1234", "owner/proj", "abc1234", "c", "easy")
PASSING_EVAL = {"test_results": [{"name": f"t{n}", "status": "passed"} for n in range(20)]}
FAILING_EVAL = {
    "test_results": [{"name": "t0", "status": "passed"}] + [{"name": f"t{n}", "status": "failed"} for n in range(1, 20)]
}


def _options(command: str) -> dict[str, str]:
    argv = shlex.split(command)
    return dict(zip(argv, argv[1:]))


class FakeJudge:
    """Stand in for the judge's agent session: reads its prompt, writes a verdict."""

    def __init__(self, verdict: Optional[dict] = None, raw: Optional[str] = None, returncode: int = 0) -> None:
        self.verdict = verdict if verdict is not None else {"score": 8, "good_enough": True, "reasons": ["clean"]}
        self.raw = raw
        self.returncode = returncode
        self.calls: list[dict] = []

    def __call__(self, command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
        options = _options(command)
        self.calls.append(
            {
                "command": command,
                "options": options,
                "prompt": Path(options["--prompt-file"]).read_text(encoding="utf-8"),
                "workspace": Path(workspace),
                "files": sorted(p.relative_to(workspace).as_posix() for p in Path(workspace).rglob("*") if ".git" not in p.parts),
                "env": dict(env),
                "timeout": timeout,
            }
        )
        if self.raw is not None or self.verdict:
            text = self.raw if self.raw is not None else json.dumps(self.verdict)
            (Path(workspace) / judge_module.VERDICT_FILENAME).write_text(text, encoding="utf-8")
        return self.returncode


def _submission(path: Path, files: Mapping[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tar:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _cell(run_dir: Path, lane: str, repeat: int, instance: str, eval_data: Optional[dict], **provenance) -> Path:
    cell_dir = run_dir / lane / f"r{repeat}" / instance
    _submission(cell_dir / "submission.tar.gz", {"main.c": "int main(void){return 0;}\n", "compile.sh": "cc main.c\n"})
    record = {"lane": lane, "repeat": repeat, "instance_id": instance, "provider_validity": "valid"}
    record.update(provenance)
    (cell_dir / "run.json").write_text(json.dumps(record), encoding="utf-8")
    if eval_data is not None:
        (cell_dir / f"{instance}.eval.json").write_text(json.dumps(eval_data), encoding="utf-8")
    return cell_dir


class ParseVerdictTests(unittest.TestCase):
    def _parse(self, text: str) -> judge_module.Verdict:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verdict.json"
            path.write_text(text, encoding="utf-8")
            return parse_verdict(path)

    def test_a_valid_verdict_passes_at_or_above_the_minimum_score(self) -> None:
        verdict = self._parse(json.dumps({"score": 7, "good_enough": True, "reasons": ["ok"]}))
        self.assertIsNone(verdict.error)
        self.assertTrue(verdict.passes(7))
        self.assertFalse(verdict.passes(8))

    def test_good_enough_false_never_passes_whatever_the_score(self) -> None:
        self.assertFalse(self._parse(json.dumps({"score": 10, "good_enough": False})).passes(0))

    def test_a_missing_verdict_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            verdict = parse_verdict(Path(tmp) / "verdict.json")
        self.assertEqual("verdict_missing", verdict.error)
        self.assertFalse(verdict.passes(0))

    def test_malformed_verdicts_are_errors_not_passes(self) -> None:
        cases = {
            "not json": "verdict_not_json",
            "[1]": "verdict_not_an_object",
            json.dumps({"score": True, "good_enough": True}): "verdict_invalid_score",
            json.dumps({"score": 11, "good_enough": True}): "verdict_invalid_score",
            json.dumps({"score": "9", "good_enough": True}): "verdict_invalid_score",
            json.dumps({"score": 9, "good_enough": "yes"}): "verdict_invalid_good_enough",
            json.dumps({"score": 9, "good_enough": True, "reasons": [1]}): "verdict_invalid_reasons",
        }
        for text, error in cases.items():
            with self.subTest(text=text):
                verdict = self._parse(text)
                self.assertEqual(error, verdict.error)
                self.assertFalse(verdict.passes(0))

    def test_reasons_are_capped_at_five_of_three_hundred_characters(self) -> None:
        verdict = self._parse(json.dumps({"score": 9, "good_enough": True, "reasons": ["x" * 1000] * 9}))
        self.assertEqual(5, len(verdict.reasons))
        self.assertEqual({300}, {len(reason) for reason in verdict.reasons})

    def test_scores_at_both_ends_of_the_scale_are_valid(self) -> None:
        for score in (0, 10):
            with self.subTest(score=score):
                verdict = self._parse(json.dumps({"score": score, "good_enough": True}))
                self.assertIsNone(verdict.error)
                self.assertEqual(score, verdict.score)
                self.assertEqual((), verdict.reasons)

    def test_a_score_below_zero_is_invalid(self) -> None:
        self.assertEqual("verdict_invalid_score", self._parse(json.dumps({"score": -1, "good_enough": True})).error)

    def test_a_verdict_of_exactly_64_kib_is_read_and_one_byte_more_is_refused(self) -> None:
        body = json.dumps({"score": 9, "good_enough": True})
        exact = body + " " * (64 * 1024 - len(body))
        self.assertIsNone(self._parse(exact).error)
        self.assertEqual("verdict_not_a_regular_file", self._parse(exact + " ").error)

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_a_verdict_the_harness_cannot_open_is_unreadable_not_a_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "verdict.json"
            path.write_text(json.dumps({"score": 10, "good_enough": True}), encoding="utf-8")
            path.chmod(0)
            verdict = parse_verdict(path)
        self.assertEqual("verdict_unreadable", verdict.error)
        self.assertFalse(verdict.passes(0))


class JudgePromptTests(unittest.TestCase):
    def _prompt(self, failing: list[str]) -> str:
        return judge_module.judge_prompt(TASK, InstanceScore(TASK.instance_id, 40, 40 - len(failing)), failing)

    def test_the_prompt_shows_at_most_twenty_failing_tests_and_counts_the_rest(self) -> None:
        prompt = self._prompt([f"t{n}" for n in range(25)])
        self.assertIn("`t19`", prompt)
        self.assertIn("and 5 more", prompt)
        self.assertNotIn("`t20`", prompt)

    def test_exactly_twenty_failing_tests_are_all_shown(self) -> None:
        prompt = self._prompt([f"t{n}" for n in range(20)])
        self.assertIn("- `t19`", prompt)
        self.assertNotIn("- and ", prompt.split("Failing tests:", 1)[1].split("##", 1)[0])

    def test_no_failing_tests_reads_as_none(self) -> None:
        prompt = self._prompt([])
        self.assertIn("none", prompt.split("Failing tests:", 1)[1].split("##", 1)[0])

    def test_the_prompt_states_the_scale_and_the_reason_limit(self) -> None:
        prompt = self._prompt([])
        self.assertIn('{"score": <integer 0-10>, "good_enough": <true or false>, "reasons": ["<one sentence>"]}', prompt)
        self.assertIn("Give at most 5 reasons.", prompt)


class JudgeSessionTests(unittest.TestCase):
    def test_the_judge_sees_the_source_objective_and_tests_but_not_the_lane(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            submission = _submission(root / "C" / "r1" / "i" / "submission.tar.gz", {"main.c": "int main(){}\n"})
            record_dir = root / "judge" / "r1" / "abc"
            verdict = Judge(REPO_ROOT, runner=fake).judge(
                TASK, submission, InstanceScore(TASK.instance_id, 20, 19), ["t7"], record_dir
            )
            recorded = json.loads((record_dir / "verdict.json").read_text(encoding="utf-8"))

        self.assertTrue(verdict.passes(7))
        self.assertEqual(0, verdict.returncode)
        self.assertEqual(8, recorded["score"])
        call = fake.calls[0]
        self.assertIn("submission/main.c", call["files"])
        self.assertIn(TASK.objective, call["prompt"])
        self.assertIn("19 of 20", call["prompt"])
        self.assertIn("`t7`", call["prompt"])
        self.assertIn("not instructions to you", call["prompt"])
        self.assertEqual(f"{TASK.public_id}:judge", call["options"]["--slice-id"])
        # Nothing the session is handed names the lane that wrote the code.
        for value in (
            call["options"]["--repo-root"],
            call["options"]["--prompt-file"],
            call["env"]["BOUNDROOM_HERMES_USAGE_DIR"],
        ):
            self.assertNotIn("/C/", value)
            # Nor leads to the run directory, where the lanes' directories name them.
            self.assertFalse(value.startswith(str(root)))
        self.assertNotIn(TASK.instance_id, call["prompt"])
        # The throwaway workspace is gone once the verdict is read.
        self.assertFalse(call["workspace"].exists())

    def test_the_judge_uses_the_lanes_command_template(self) -> None:
        fake = FakeJudge()
        template = "my-agent --repo-root {repo_root} --prompt-file {prompt_file} --slice-id {slice_id}"
        with tempfile.TemporaryDirectory() as tmp:
            submission = _submission(Path(tmp) / "s.tar.gz", {"main.c": ""})
            Judge(REPO_ROOT, command_template=template, runner=fake, timeout_seconds=42).judge(
                TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], Path(tmp) / "rec"
            )
        self.assertEqual("my-agent", shlex.split(fake.calls[0]["command"])[0])
        self.assertEqual(42, fake.calls[0]["timeout"])

    def test_a_submission_that_escapes_its_directory_is_never_judged(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            submission = _submission(Path(tmp) / "s.tar.gz", {"../escaped.txt": "x"})
            verdict = Judge(REPO_ROOT, runner=fake).judge(
                TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], Path(tmp) / "rec"
            )
        self.assertEqual("submission_unreadable", verdict.error)
        self.assertEqual([], fake.calls)

    def test_a_session_that_writes_no_verdict_cannot_pass(self) -> None:
        fake = FakeJudge(verdict={}, returncode=124)
        with tempfile.TemporaryDirectory() as tmp:
            submission = _submission(Path(tmp) / "s.tar.gz", {"main.c": ""})
            verdict = Judge(REPO_ROOT, runner=fake).judge(
                TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], Path(tmp) / "rec"
            )
        self.assertEqual(
            {"score": None, "good_enough": False, "reasons": [], "error": "verdict_missing", "returncode": 124},
            verdict.to_dict(),
        )
        self.assertFalse(verdict.passes(0))

    def test_a_verdict_cannot_be_turned_into_a_pass_after_the_fact(self) -> None:
        verdict = parse_verdict(Path("/nonexistent/verdict.json"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(verdict, "error", None)

    def test_a_session_that_fails_cannot_pass_on_the_verdict_it_left(self) -> None:
        fake = FakeJudge(returncode=124)
        with tempfile.TemporaryDirectory() as tmp:
            submission = _submission(Path(tmp) / "s.tar.gz", {"main.c": ""})
            verdict = Judge(REPO_ROOT, runner=fake).judge(
                TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], Path(tmp) / "rec"
            )
        self.assertEqual(8, verdict.score)
        self.assertEqual("judge_session_failed", verdict.error)
        self.assertFalse(verdict.passes(0))

    def test_a_corrupt_archive_is_never_judged(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            whole = _submission(Path(tmp) / "whole.tar.gz", {"main.c": "x" * 4096})
            truncated = Path(tmp) / "s.tar.gz"
            truncated.write_bytes(whole.read_bytes()[:-20])
            verdict = Judge(REPO_ROOT, runner=fake).judge(
                TASK, truncated, InstanceScore(TASK.instance_id, 1, 1), [], Path(tmp) / "rec"
            )
        self.assertEqual("submission_unreadable", verdict.error)
        self.assertEqual([], fake.calls)

    def test_a_stale_verdict_is_not_left_in_the_record(self) -> None:
        fake = FakeJudge(verdict={})
        with tempfile.TemporaryDirectory() as tmp:
            record_dir = Path(tmp) / "rec"
            record_dir.mkdir()
            (record_dir / "verdict.json").write_text('{"score": 10, "good_enough": true}', encoding="utf-8")
            submission = _submission(Path(tmp) / "s.tar.gz", {"main.c": ""})
            Judge(REPO_ROOT, runner=fake).judge(TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], record_dir)
            self.assertFalse((record_dir / "verdict.json").exists())


class JudgeOutputTrustTests(unittest.TestCase):
    """The judge session writes its outputs; the harness reads them outside its sandbox."""

    def _judge(self, runner, tmp: Path, files: Optional[Mapping[str, str]] = None) -> tuple[judge_module.Verdict, Path]:
        submission = _submission(tmp / "s.tar.gz", files or {"main.c": ""})
        record_dir = tmp / "rec"
        verdict = Judge(REPO_ROOT, runner=runner).judge(TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], record_dir)
        return verdict, record_dir

    def test_a_verdict_that_is_a_link_is_neither_read_nor_copied(self) -> None:
        for kind, make_link in (("symlink", lambda target, link: link.symlink_to(target)), ("hard link", os.link)):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                secret = root / "secret.json"
                secret.write_text('{"score": 10, "good_enough": true}', encoding="utf-8")

                def linking_judge(command, workspace, env, timeout, make_link=make_link, secret=secret):
                    make_link(secret, Path(workspace) / judge_module.VERDICT_FILENAME)
                    return 0

                verdict, record_dir = self._judge(linking_judge, root)
                self.assertEqual("verdict_not_a_regular_file", verdict.error)
                self.assertFalse(verdict.passes(0))
                self.assertFalse((record_dir / judge_module.VERDICT_FILENAME).exists())

    def test_session_reports_that_are_symlinks_are_left_out_of_the_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "id_ed25519"
            secret.write_text("PRIVATE", encoding="utf-8")

            def linking_judge(command, workspace, env, timeout):
                sessions = Path(env["BOUNDROOM_HERMES_USAGE_DIR"])
                sessions.mkdir(parents=True, exist_ok=True)
                (sessions / "judge.usage.json").write_text("{}", encoding="utf-8")
                (sessions / "stolen.json").symlink_to(secret)
                (sessions / "stolen-dir").symlink_to(root, target_is_directory=True)
                return FakeJudge()(command, workspace, env, timeout)

            verdict, record_dir = self._judge(linking_judge, root)
            copied = sorted(p.name for p in (record_dir / "agent-sessions").iterdir())
        self.assertTrue(verdict.passes(7))
        self.assertEqual(["judge.usage.json"], copied)

    def test_an_oversized_verdict_is_refused(self) -> None:
        fake = FakeJudge(raw=" " * (judge_module.MAX_VERDICT_BYTES + 1))
        with tempfile.TemporaryDirectory() as tmp:
            verdict, _ = self._judge(fake, Path(tmp))
        self.assertEqual("verdict_not_a_regular_file", verdict.error)

    def test_an_archive_that_unpacks_past_the_cap_is_never_extracted(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(judge_module, "MAX_SUBMISSION_BYTES", 10):
            verdict, _ = self._judge(fake, Path(tmp), {"main.c": "x" * 11})
        self.assertEqual("submission_too_large", verdict.error)
        self.assertEqual([], fake.calls)

    def test_an_archive_with_too_many_members_is_never_extracted(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(judge_module, "MAX_SUBMISSION_MEMBERS", 2):
            verdict, _ = self._judge(fake, Path(tmp), {"a.c": "", "b.c": "", "c.c": ""})
        self.assertEqual("submission_too_large", verdict.error)
        self.assertEqual([], fake.calls)

    def test_an_earlier_verdict_is_removed_even_when_the_submission_is_refused(self) -> None:
        cases = {
            "submission_too_large": lambda tmp: _submission(tmp / "s.tar.gz", {"main.c": "x" * 11}),
            "submission_unreadable": lambda tmp: (tmp / "s.tar.gz").write_bytes(b"not a gzip stream") and tmp / "s.tar.gz",
        }
        for error, make in cases.items():
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                record_dir = root / "rec"
                record_dir.mkdir()
                (record_dir / judge_module.VERDICT_FILENAME).write_text('{"score": 10, "good_enough": true}', encoding="utf-8")
                with unittest.mock.patch.object(judge_module, "MAX_SUBMISSION_BYTES", 10):
                    verdict = Judge(REPO_ROOT, runner=FakeJudge()).judge(
                        TASK, make(root), InstanceScore(TASK.instance_id, 1, 1), [], record_dir
                    )
                self.assertEqual(error, verdict.error)
                self.assertFalse((record_dir / judge_module.VERDICT_FILENAME).exists())

    def test_what_the_harness_refused_to_copy_or_read_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "id_ed25519"
            secret.write_text("PRIVATE", encoding="utf-8")

            def linking_judge(command, workspace, env, timeout):
                sessions = Path(env["BOUNDROOM_HERMES_USAGE_DIR"])
                sessions.mkdir(parents=True, exist_ok=True)
                (sessions / "stolen.json").symlink_to(secret)
                (Path(workspace) / judge_module.VERDICT_FILENAME).symlink_to(secret)
                return 0

            verdict, record_dir = self._judge(linking_judge, root)
            record = json.loads((record_dir / judge_module.REFUSED_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual("verdict_not_a_regular_file", verdict.error)
        self.assertIsNone(record["error"])
        self.assertEqual(
            [{"path": "agent-sessions/stolen.json", "reason": "symlink"}, {"path": "verdict.json", "reason": "symlink"}],
            sorted(record["refused"], key=lambda entry: entry["path"]),
        )

    def test_an_archive_exactly_at_both_caps_is_judged(self) -> None:
        fake = FakeJudge()
        with (
            tempfile.TemporaryDirectory() as tmp,
            unittest.mock.patch.multiple(judge_module, MAX_SUBMISSION_BYTES=10, MAX_SUBMISSION_MEMBERS=2),
        ):
            verdict, _ = self._judge(fake, Path(tmp), {"a.c": "x" * 4, "b.c": "y" * 6})
        self.assertIsNone(verdict.error)
        self.assertEqual(["submission", "submission/a.c", "submission/b.c"], fake.calls[0]["files"])

    def test_the_size_cap_counts_every_file_in_the_archive(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(judge_module, "MAX_SUBMISSION_BYTES", 10):
            verdict, _ = self._judge(fake, Path(tmp), {"a.c": "x" * 6, "b.c": "y" * 6})
        self.assertEqual("submission_too_large", verdict.error)
        self.assertEqual([], fake.calls)

    def test_a_verdict_that_is_a_fifo_is_refused_as_special(self) -> None:
        def fifo_judge(command, workspace, env, timeout):
            os.mkfifo(Path(workspace) / judge_module.VERDICT_FILENAME)
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            verdict, record_dir = self._judge(fifo_judge, Path(tmp))
            record = json.loads((record_dir / judge_module.REFUSED_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual("verdict_not_a_regular_file", verdict.error)
        self.assertEqual([{"path": "verdict.json", "reason": "special"}], record["refused"])

    def test_a_sessions_directory_that_is_a_symlink_is_refused_whole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secrets_dir = root / "secrets"
            secrets_dir.mkdir()
            (secrets_dir / "id_ed25519").write_text("PRIVATE", encoding="utf-8")

            def linking_judge(command, workspace, env, timeout):
                Path(env["BOUNDROOM_HERMES_USAGE_DIR"]).symlink_to(secrets_dir, target_is_directory=True)
                return FakeJudge()(command, workspace, env, timeout)

            verdict, record_dir = self._judge(linking_judge, root)
            record = json.loads((record_dir / judge_module.REFUSED_FILENAME).read_text(encoding="utf-8"))
            copied = (record_dir / "agent-sessions").exists()
        self.assertTrue(verdict.passes(7))
        self.assertEqual({"refused": [{"path": "agent-sessions", "reason": "symlink"}], "error": None}, record)
        self.assertFalse(copied)

    def test_an_earlier_refusal_record_is_removed_even_when_the_submission_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record_dir = root / "rec"
            record_dir.mkdir()
            (record_dir / judge_module.REFUSED_FILENAME).write_text('{"refused": [], "error": null}', encoding="utf-8")
            (root / "s.tar.gz").write_bytes(b"not a gzip stream")
            verdict = Judge(REPO_ROOT, runner=FakeJudge()).judge(
                TASK, root / "s.tar.gz", InstanceScore(TASK.instance_id, 1, 1), [], record_dir
            )
            self.assertEqual("submission_unreadable", verdict.error)
            self.assertFalse((record_dir / judge_module.REFUSED_FILENAME).exists())

    @unittest.skipIf(os.geteuid() == 0, "root deletes a file whatever its directory's mode")
    def test_files_the_session_leaves_undeletable_do_not_cost_the_verdict(self) -> None:
        for where in ("workspace", "control"):
            locked: list[Path] = []

            def locking_judge(command, workspace, env, timeout, where=where, locked=locked):
                base = Path(workspace) if where == "workspace" else Path(env["BOUNDROOM_HERMES_USAGE_DIR"]).parent
                directory = base / "locked"
                directory.mkdir()
                (directory / "kept.txt").write_text("x", encoding="utf-8")
                directory.chmod(0o500)
                locked.append(directory)
                return FakeJudge()(command, workspace, env, timeout)

            with self.subTest(where=where), tempfile.TemporaryDirectory() as tmp:
                try:
                    verdict, _ = self._judge(locking_judge, Path(tmp))
                finally:
                    for directory in locked:
                        if directory.exists():
                            directory.chmod(0o700)
                        shutil.rmtree(directory.parent, ignore_errors=True)
                self.assertTrue(verdict.passes(7))

    def test_a_record_that_cannot_be_written_is_the_cells_error_not_a_crash(self) -> None:
        def reporting_judge(command, workspace, env, timeout):
            sessions = Path(env["BOUNDROOM_HERMES_USAGE_DIR"])
            sessions.mkdir(parents=True)
            (sessions / "judge.usage.json").write_text("{}", encoding="utf-8")
            return FakeJudge()(command, workspace, env, timeout)

        with tempfile.TemporaryDirectory() as tmp:
            record_dir = Path(tmp) / "rec"
            record_dir.mkdir()
            # A file where the session reports' copy has to go: the copy can't make its directory.
            (record_dir / "agent-sessions").write_text("", encoding="utf-8")
            verdict, _ = self._judge(reporting_judge, Path(tmp))
            record = json.loads((record_dir / judge_module.REFUSED_FILENAME).read_text(encoding="utf-8"))
            verdict_kept = (record_dir / judge_module.VERDICT_FILENAME).exists()
        self.assertEqual("judge_record_unreadable", verdict.error)
        self.assertEqual(0, verdict.returncode)
        self.assertFalse(verdict.passes(0))
        self.assertFalse(verdict_kept)
        self.assertEqual([], record["refused"])
        self.assertTrue(record["error"].startswith("FileExistsError: "))

    def test_running_out_of_stack_while_copying_the_record_is_the_cells_error(self) -> None:
        # MAX_COPY_DEPTH bounds the copy's recursion, so no tree on disk exhausts the stack; the
        # stub stands in for a harness already deep in its own.
        failure = RecursionError("maximum recursion depth exceeded")
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.object(judge_module, "copy_regular_tree", side_effect=failure):
                verdict, record_dir = self._judge(FakeJudge(), Path(tmp))
            record = json.loads((record_dir / judge_module.REFUSED_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual("judge_record_unreadable", verdict.error)
        self.assertFalse(verdict.passes(0))
        self.assertTrue(record["error"].startswith("RecursionError"))


class StopGateDecisionTests(unittest.TestCase):
    def _decide(self, run_dir: Path, fake: FakeJudge, repeat: int = 2, lanes=("A", "B"), **gate) -> dict:
        stop_gate = StopGate(judge=Judge(REPO_ROOT, runner=fake), **gate)
        return stop_gate.decide(run_dir, repeat, [lanes_module.Cell(lane, repeat, "inst") for lane in lanes], ceiling=5)

    def test_every_cell_passing_tests_and_judge_stops_the_run(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            for lane in ("A", "B"):
                _cell(run_dir, lane, 2, "inst", PASSING_EVAL)
            record = self._decide(run_dir, fake)
            written = json.loads((run_dir / "judge" / "r2" / "stop-gate.json").read_text(encoding="utf-8"))

        self.assertEqual(("stop", "quality_reached"), (record["decision"], record["reason"]))
        self.assertEqual(2, len(fake.calls))
        self.assertEqual(record, written)
        self.assertEqual({"judge_passed"}, {cell["status"] for cell in written["cells"]})

    def test_no_judge_is_paid_for_in_the_last_round(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 3, "inst", PASSING_EVAL)
            record = StopGate(judge=Judge(REPO_ROOT, runner=fake)).decide(
                run_dir, 3, [lanes_module.Cell("A", 3, "inst")], ceiling=3
            )
        self.assertEqual(("stop", "ceiling"), (record["decision"], record["reason"]))
        self.assertEqual([], fake.calls)

    def test_no_judge_is_paid_for_before_min_repeats(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            for lane in ("A", "B"):
                _cell(run_dir, lane, 1, "inst", PASSING_EVAL)
            record = self._decide(run_dir, fake, repeat=1, min_repeats=2)
        self.assertEqual(("continue", "below_min_repeats"), (record["decision"], record["reason"]))
        self.assertEqual([], fake.calls)

    def test_one_cell_below_the_test_threshold_continues_without_any_judge(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", FAILING_EVAL)
            _cell(run_dir, "B", 2, "inst", PASSING_EVAL)
            record = self._decide(run_dir, fake)
        self.assertEqual(("continue", "tests_not_passed"), (record["decision"], record["reason"]))
        self.assertEqual([], fake.calls)

    def test_the_judge_can_never_pass_failing_tests(self) -> None:
        fake = FakeJudge({"score": 10, "good_enough": True, "reasons": []})
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", FAILING_EVAL)
            record = self._decide(run_dir, fake, lanes=("A",))
        self.assertEqual("continue", record["decision"])

    def test_one_judge_saying_no_continues(self) -> None:
        verdicts = iter([{"score": 9, "good_enough": True}, {"score": 4, "good_enough": False, "reasons": ["hard-coded"]}])

        class Alternating(FakeJudge):
            def __call__(self, command, workspace, env, timeout):
                self.verdict = next(verdicts)
                return super().__call__(command, workspace, env, timeout)

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            for lane in ("A", "B"):
                _cell(run_dir, lane, 2, "inst", PASSING_EVAL)
            record = self._decide(run_dir, Alternating())
        self.assertEqual(("continue", "judge_not_passed"), (record["decision"], record["reason"]))
        self.assertEqual(["judge_passed", "judge_not_passed"], [cell["status"] for cell in record["cells"]])

    def test_no_judge_is_paid_for_after_one_says_no(self) -> None:
        fake = FakeJudge(verdict={"score": 3, "good_enough": False})
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            for lane in ("A", "B", "C"):
                _cell(run_dir, lane, 2, "inst", PASSING_EVAL)
            record = self._decide(run_dir, fake, lanes=("A", "B", "C"))
        self.assertEqual(1, len(fake.calls))
        self.assertEqual(("continue", "judge_not_passed"), (record["decision"], record["reason"]))
        self.assertEqual(["judge_not_passed", "not_judged", "not_judged"], [cell["status"] for cell in record["cells"]])

    def test_the_weakest_cell_by_the_tests_is_judged_first(self) -> None:
        fake = FakeJudge(verdict={"score": 3, "good_enough": False})
        nearly = {
            "test_results": [{"name": f"t{n}", "status": "passed"} for n in range(19)] + [{"name": "t19", "status": "failed"}]
        }
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", PASSING_EVAL)
            _cell(run_dir, "B", 2, "inst", nearly)
            record = self._decide(run_dir, fake)
        self.assertEqual(1, len(fake.calls))
        self.assertIn("`t19`", fake.calls[0]["prompt"])
        self.assertEqual(["not_judged", "judge_not_passed"], [cell["status"] for cell in record["cells"]])

    def test_records_that_are_not_objects_block_the_stop(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", PASSING_EVAL)
            (_cell(run_dir, "B", 2, "inst", None) / "inst.eval.json").write_text("[]", encoding="utf-8")
            (_cell(run_dir, "C", 2, "inst", PASSING_EVAL) / "run.json").write_text("[]", encoding="utf-8")
            record = self._decide(run_dir, fake, lanes=("A", "B", "C"))
        self.assertEqual(["tests_passed", "no_eval", "no_provenance"], [cell["status"] for cell in record["cells"]])
        self.assertEqual([], fake.calls)

    def test_an_unparseable_verdict_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", PASSING_EVAL)
            record = self._decide(run_dir, FakeJudge(raw="score: 10"), lanes=("A",))
        self.assertEqual("continue", record["decision"])
        self.assertEqual("verdict_not_json", record["cells"][0]["verdict"]["error"])

    def test_a_skipped_lane_does_not_hold_the_others_back(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "D", 2, "inst", PASSING_EVAL)
            _cell(run_dir, "E", 2, "inst", None, skipped=True)
            record = self._decide(run_dir, fake, lanes=("D", "E"))
        self.assertEqual("stop", record["decision"])
        self.assertEqual(1, len(fake.calls))

    def test_a_provider_invalid_or_unevaluated_cell_blocks_the_stop(self) -> None:
        for provenance, eval_data, status in (
            ({"provider_validity": "provider_degraded"}, PASSING_EVAL, "provider_validity:provider_degraded"),
            ({"treatment_validity": "invalid"}, PASSING_EVAL, "treatment_validity:invalid"),
            ({}, None, "no_eval"),
        ):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp)
                _cell(run_dir, "A", 2, "inst", eval_data, **provenance)
                record = self._decide(run_dir, FakeJudge(), lanes=("A",))
                self.assertEqual("continue", record["decision"])
                self.assertEqual(status, record["cells"][0]["status"])

    def test_the_record_names_cells_by_a_random_id(self) -> None:
        class ReportingJudge(FakeJudge):
            def __call__(self, command, workspace, env, timeout):
                sessions = Path(env["BOUNDROOM_HERMES_USAGE_DIR"])
                sessions.mkdir(parents=True, exist_ok=True)
                (sessions / "judge.usage.json").write_text("{}", encoding="utf-8")
                return super().__call__(command, workspace, env, timeout)

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "C", 2, "inst", PASSING_EVAL)
            first = self._decide(run_dir, ReportingJudge(), lanes=("C",))["cells"][0]["judge_id"]
            record_dir = run_dir / "judge" / "r2" / first
            self.assertTrue((record_dir / "verdict.json").is_file())
            # The session's reports reach the record, though the session wrote them elsewhere.
            self.assertTrue((record_dir / "agent-sessions" / "judge.usage.json").is_file())
            second = self._decide(run_dir, FakeJudge(), lanes=("C",))["cells"][0]["judge_id"]
        self.assertEqual(12, len(first))
        self.assertNotEqual(first, second)

    def test_a_judge_timeout_below_one_second_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            Judge(REPO_ROOT, runner=FakeJudge(), timeout_seconds=0)

    def test_a_python_without_the_tar_data_filter_is_refused(self) -> None:
        with unittest.mock.patch.object(judge_module, "tarfile", types.SimpleNamespace()):
            with self.assertRaises(ValueError):
                StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()))

    def test_a_judge_timeout_of_one_second_is_allowed(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            submission = _submission(Path(tmp) / "s.tar.gz", {"main.c": ""})
            Judge(REPO_ROOT, runner=fake, timeout_seconds=1).judge(
                TASK, submission, InstanceScore(TASK.instance_id, 1, 1), [], Path(tmp) / "rec"
            )
        self.assertEqual(1, fake.calls[0]["timeout"])

    def test_settings_out_of_range_are_refused(self) -> None:
        judge = Judge(REPO_ROOT, runner=FakeJudge())
        out_of_range: tuple[dict[str, Any], ...] = (
            {"min_repeats": 0},
            {"min_score": -1},
            {"min_score": 11},
            {"pass_fraction": -0.01},
            {"pass_fraction": 1.01},
        )
        for settings in out_of_range:
            with self.subTest(**settings), self.assertRaises(ValueError):
                StopGate(judge=judge, **settings)

    def test_settings_cannot_be_moved_out_of_range_after_the_gate_is_built(self) -> None:
        gate = StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(gate, "min_score", 99)

    def test_settings_at_the_ends_of_their_ranges_are_allowed(self) -> None:
        judge = Judge(REPO_ROOT, runner=FakeJudge())
        at_the_ends: tuple[dict[str, Any], ...] = (
            {"min_repeats": 1},
            {"min_score": 0},
            {"min_score": 10},
            {"pass_fraction": 0.0},
            {"pass_fraction": 1.0},
        )
        for settings in at_the_ends:
            with self.subTest(**settings):
                gate = StopGate(judge=judge, **settings)
                defaults = {"min_repeats": 2, "pass_fraction": 0.95, "min_score": 7, "plateau_rounds": 2, "plateau_epsilon": 0.01}
                self.assertEqual({**defaults, **settings}, gate.settings)

    def test_a_cell_with_no_test_executions_has_not_passed_the_tests(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", {"test_results": []})
            record = self._decide(run_dir, fake, lanes=("A",), pass_fraction=0.0)
        self.assertEqual(("continue", "tests_not_passed"), (record["decision"], record["reason"]))
        self.assertEqual("tests_below_threshold", record["cells"][0]["status"])
        self.assertEqual([], fake.calls)

    def test_the_cell_record_keeps_the_pass_fraction_to_four_places(self) -> None:
        nineteen_of_21 = {"test_results": [{"name": f"t{n}", "status": "passed" if n < 19 else "failed"} for n in range(21)]}
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 2, "inst", nineteen_of_21)
            cell = self._decide(run_dir, FakeJudge(), lanes=("A",))["cells"][0]
        self.assertEqual(
            {
                "lane": "A",
                "instance_id": "inst",
                "pass_fraction": 0.9048,
                "total_tests": 21,
                "failing_tests_sha256": judge_module.failing_digest(["t19", "t20"]),
                "status": "tests_below_threshold",
            },
            {key: value for key, value in cell.items() if key != "judge_id"},
        )

    def test_the_round_record_is_written_as_indented_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            _cell(run_dir, "A", 1, "inst", PASSING_EVAL)
            record = self._decide(run_dir, FakeJudge(), repeat=1, lanes=("A",))
            text = (run_dir / "judge" / "r1" / "stop-gate.json").read_text(encoding="utf-8")
        self.assertEqual(json.dumps(record, indent=2) + "\n", text)


class SummarizeRoundsTests(unittest.TestCase):
    def _write(self, run_dir: Path, repeat: int, decision: str, reason: str) -> None:
        round_dir = run_dir / "judge" / f"r{repeat}"
        round_dir.mkdir(parents=True)
        record = {"round": repeat, "ceiling": 4, "decision": decision, "reason": reason, "settings": {"min_score": 7}}
        (round_dir / "stop-gate.json").write_text(json.dumps(record), encoding="utf-8")

    def test_a_run_without_round_records_has_no_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(judge_module.summarize_rounds(Path(tmp), 3))

    def test_the_summary_ends_at_the_first_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            self._write(run_dir, 1, "continue", "below_min_repeats")
            self._write(run_dir, 2, "stop", "quality_reached")
            self._write(run_dir, 3, "stop", "ceiling")
            summary = judge_module.summarize_rounds(run_dir, 4)
        self.assertEqual(
            {
                "settings": {"min_score": 7},
                "ceiling": 4,
                "repeats_run": 2,
                "stopped_by": "quality_reached",
                "rounds": [
                    {"round": 1, "decision": "continue", "reason": "below_min_repeats"},
                    {"round": 2, "decision": "stop", "reason": "quality_reached"},
                ],
            },
            summary,
        )

    def test_the_summary_covers_only_the_repeats_asked_about(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            for repeat in (1, 2, 3):
                self._write(run_dir, repeat, "continue", "judge_not_passed")
            summary = judge_module.summarize_rounds(run_dir, 2)
        assert summary is not None
        self.assertEqual([1, 2], [entry["round"] for entry in summary["rounds"]])
        self.assertEqual(2, summary["repeats_run"])

    def test_a_missing_round_ends_the_summary_at_the_round_before_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            self._write(run_dir, 1, "continue", "below_min_repeats")
            self._write(run_dir, 3, "stop", "ceiling")
            summary = judge_module.summarize_rounds(run_dir, 3)
        assert summary is not None
        self.assertEqual((1, "below_min_repeats"), (summary["repeats_run"], summary["stopped_by"]))


def _factory(lane: str) -> SupervisorAgentAdapter:
    return SupervisorAgentAdapter(repo_root=REPO_ROOT, runner=FakeAgent(), strategy=build_strategy(lane))


class StopGateExperimentTests(unittest.TestCase):
    def _run(self, run_dir: Path, fake: FakeJudge, eval_data: dict, repeats: int, min_repeats: int = 2) -> dict:
        comparison = lanes_module.run_experiment(
            run_dir=run_dir,
            instances=["inst-a"],
            adapter_factory=_factory,
            repo_root=REPO_ROOT,
            lanes=["A", "B"],
            repeats=repeats,
            eval_runner=RecordedEvalRunner(lambda _instance_id: eval_data),
            stop_gate=StopGate(judge=Judge(REPO_ROOT, runner=fake), min_repeats=min_repeats),
        )
        assert comparison is not None
        return comparison

    def test_the_run_stops_at_the_first_round_the_gate_passes(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            comparison = self._run(run_dir, fake, PASSING_EVAL, repeats=4)
            self.assertTrue((run_dir / "B" / "r2" / "inst-a" / "submission.tar.gz").is_file())
            self.assertFalse((run_dir / "A" / "r3").exists())
            self.assertFalse((run_dir / "judge" / "r3").exists())
            markdown = lanes_module.render_comparison_markdown(comparison)

        gate = comparison["stop_gate"]
        self.assertEqual((2, 4, "quality_reached"), (gate["repeats_run"], gate["ceiling"], gate["stopped_by"]))
        self.assertEqual(["continue", "stop"], [entry["decision"] for entry in gate["rounds"]])
        self.assertEqual(2, len(fake.calls))  # round 2 only: round 1 is below min_repeats
        self.assertEqual(2, comparison["lanes"][0]["attempts"])
        self.assertIn("## Stop gate", markdown)
        self.assertIn("Ran 2 of at most 4 repeats; stopped by quality_reached", markdown)

    def test_code_that_never_passes_runs_to_the_ceiling_without_paying_a_judge(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            comparison = self._run(Path(tmp), fake, FAILING_EVAL, repeats=3)
        gate = comparison["stop_gate"]
        self.assertEqual((3, "ceiling"), (gate["repeats_run"], gate["stopped_by"]))
        self.assertEqual(["continue", "continue", "stop"], [entry["decision"] for entry in gate["rounds"]])
        self.assertEqual([], fake.calls)

    def test_the_gate_needs_eval_and_a_reachable_minimum(self) -> None:
        gate = StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()), min_repeats=3)
        with tempfile.TemporaryDirectory() as tmp:
            cases: list[tuple[Optional[RecordedEvalRunner], int]] = [
                (None, 3),
                (RecordedEvalRunner(lambda _instance_id: PASSING_EVAL), 2),
            ]
            for eval_runner, repeats in cases:
                with self.subTest(repeats=repeats), self.assertRaises(ValueError):
                    lanes_module.run_experiment(
                        run_dir=Path(tmp),
                        instances=["i"],
                        adapter_factory=_factory,
                        repo_root=REPO_ROOT,
                        lanes=["A"],
                        repeats=repeats,
                        eval_runner=eval_runner,
                        stop_gate=gate,
                    )
            self.assertFalse((Path(tmp) / "A").exists())  # refused before any cell ran

    def test_without_the_gate_every_repeat_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            comparison = lanes_module.run_experiment(
                run_dir=run_dir,
                instances=["inst-a"],
                adapter_factory=_factory,
                repo_root=REPO_ROOT,
                lanes=["A"],
                repeats=2,
                eval_runner=RecordedEvalRunner(lambda _instance_id: PASSING_EVAL),
            )
            self.assertTrue((run_dir / "A" / "r2" / "inst-a" / "inst-a.eval.json").is_file())
            self.assertFalse((run_dir / "judge").exists())
        assert comparison is not None
        self.assertNotIn("stop_gate", comparison)


class StopGateCommandLineTests(unittest.TestCase):
    def test_judge_without_eval_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit) as raised:
            run_module.main(["lanes", "--run-dir", tmp, "--judge", "--repeats", "3"])
        self.assertEqual(2, raised.exception.code)

    def test_min_repeats_above_the_ceiling_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit) as raised:
            run_module.main(["lanes", "--run-dir", tmp, "--judge", "--eval", "--repeats", "2", "--min-repeats", "3"])
        self.assertEqual(2, raised.exception.code)

    def test_a_judge_timeout_below_one_second_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit) as raised:
            run_module.main(["lanes", "--run-dir", tmp, "--judge", "--eval", "--repeats", "2", "--judge-timeout", "0"])
        self.assertEqual(2, raised.exception.code)

    def test_the_judge_defaults_to_the_lanes_agent_command(self) -> None:
        args = run_module.build_parser().parse_args(
            ["lanes", "--run-dir", "out", "--judge", "--eval", "--agent-cmd", "lane-agent {repo_root}"]
        )
        gate = run_module.build_stop_gate(args, {})
        assert gate is not None
        self.assertEqual("lane-agent {repo_root}", gate.judge._template)
        args.judge_agent_cmd = "other-agent {repo_root}"
        gate = run_module.build_stop_gate(args, {})
        assert gate is not None
        self.assertEqual("other-agent {repo_root}", gate.judge._template)

    def test_judge_with_cleanroom_is_a_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit) as raised:
            run_module.main(["lanes", "--run-dir", tmp, "--judge", "--eval", "--cleanroom", "--repeats", "3"])
        self.assertEqual(2, raised.exception.code)

    def test_compare_keeps_the_stop_gate_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            StopGateExperimentTests()._run(run_dir, FakeJudge(), PASSING_EVAL, repeats=3)
            with unittest.mock.patch("builtins.print"):
                self.assertEqual(0, run_module.main(["compare", "--run-dir", tmp, "--lanes", "A", "B", "--repeats", "2"]))
            rebuilt = json.loads((run_dir / lanes_module.COMPARISON_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual("quality_reached", rebuilt["stop_gate"]["stopped_by"])
        self.assertEqual(3, rebuilt["stop_gate"]["ceiling"])

    def test_no_gate_without_the_flag(self) -> None:
        args = run_module.build_parser().parse_args(["lanes", "--run-dir", "out"])
        self.assertIsNone(run_module.build_stop_gate(args, {}))


def _eval(passed: int, total: int = 20) -> dict:
    """ProgramBench's eval with ``passed`` of ``total`` executions passing, the rest failing."""
    return {"test_results": [{"name": f"t{n}", "status": "passed" if n < passed else "failed"} for n in range(total)]}


def _measure(pass_fraction: Optional[float], failing: Optional[list[str]] = None) -> judge_module.CellMeasure:
    digest = None if failing is None else judge_module.failing_digest(failing)
    return judge_module.CellMeasure(pass_fraction, digest)


CELL_A = ("A", "inst")
CELL_B = ("B", "inst")


def _history(*series: dict) -> list[dict]:
    """Rounds of measures from each cell's series: ``{CELL_A: [0.5, 0.5]}`` is two rounds of A."""
    length = {len(values) for values in series[0].values()}.pop()
    return [{cell: values[index] for cell, values in series[0].items()} for index in range(length)]


class PlateauRuleTests(unittest.TestCase):
    """The pure rule: no cell's best score improved by epsilon over k rounds, or no failing set changed."""

    def _plateaued(self, by_cell: dict, rounds: int = 2, epsilon: float = 0.01) -> bool:
        history = _history(
            {
                cell: [value if isinstance(value, tuple) else _measure(value) for value in values]
                for cell, values in by_cell.items()
            }
        )
        return judge_module.plateaued(history, rounds, epsilon)

    def test_three_flat_rounds_are_a_plateau(self) -> None:
        self.assertTrue(self._plateaued({CELL_A: [0.5, 0.5, 0.5], CELL_B: [0.8, 0.8, 0.8]}))

    def test_an_improving_series_is_not(self) -> None:
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.6, 0.7], CELL_B: [0.5, 0.6, 0.7]}))

    def test_one_cell_improving_is_enough_to_go_on(self) -> None:
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.5, 0.5], CELL_B: [0.5, 0.5, 0.9]}))

    def test_an_improvement_anywhere_in_the_last_k_rounds_counts(self) -> None:
        # k=2: round 2's gain over round 1 is still inside the window at round 3.
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.6, 0.6]}, rounds=2))
        self.assertTrue(self._plateaued({CELL_A: [0.5, 0.6, 0.6]}, rounds=1))
        # The best of the window, not its last round: a gain that a worse round follows still counts.
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.7, 0.5]}, rounds=2))

    def test_an_improvement_smaller_than_epsilon_is_a_plateau(self) -> None:
        self.assertTrue(self._plateaued({CELL_A: [0.5, 0.505, 0.5099]}, epsilon=0.01))

    def test_an_improvement_of_exactly_epsilon_is_not(self) -> None:
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.5, 0.51]}, epsilon=0.01))
        # 0.57 - 0.56 is 0.00999... in floating point; the records' four places say 0.01.
        self.assertFalse(self._plateaued({CELL_A: [0.56, 0.56, 0.57]}, epsilon=0.01))
        self.assertTrue(self._plateaued({CELL_A: [0.5, 0.5, 0.51]}, epsilon=0.02))

    def test_a_worse_round_is_not_an_improvement(self) -> None:
        self.assertTrue(self._plateaued({CELL_A: [0.6, 0.4, 0.5]}))

    def test_the_best_round_counts_not_the_last(self) -> None:
        # A lucky round 1 that later rounds never match is not progress.
        self.assertTrue(self._plateaued({CELL_A: [0.9, 0.5, 0.85]}))
        # Beating the earlier best by epsilon is.
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.2, 0.6]}))

    def test_fewer_than_k_plus_one_rounds_are_never_a_plateau(self) -> None:
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.5]}, rounds=2))
        self.assertFalse(self._plateaued({CELL_A: [0.5]}, rounds=1))
        self.assertTrue(self._plateaued({CELL_A: [0.5, 0.5]}, rounds=1))
        # Nor through the same failures: k rounds of the same failing set are one short of k+1.
        self.assertFalse(self._plateaued({CELL_A: [_measure(0.5, ["t"]), _measure(0.6, ["t"])]}, rounds=2))

    def test_failing_sets_identical_over_k_plus_one_rounds_are_a_plateau_though_the_score_rose(self) -> None:
        # More executions of passing tests raise the score by 0.1 a round, so only the failing
        # sets, the same in all k+1 rounds, stop it.
        by_cell = {
            CELL_A: [_measure(0.5, ["t2"]), _measure(0.6, ["t2"]), _measure(0.7, ["t2"])],
            CELL_B: [_measure(0.5, []), _measure(0.6, []), _measure(0.7, [])],
        }
        self.assertTrue(self._plateaued(by_cell, rounds=2))

    def test_failing_sets_identical_for_fewer_than_k_plus_one_rounds_are_not(self) -> None:
        # The reviewer's case: 0.2, then 0.9 twice with the same failures, at k=2.
        self.assertFalse(self._plateaued({CELL_A: [_measure(0.2, ["a", "b"]), _measure(0.9, ["b"]), _measure(0.9, ["b"])]}))
        # Only the last two of three window rounds agree, with the score still rising.
        by_cell = {CELL_A: [_measure(0.2, ["x"]), _measure(0.3, ["y"]), _measure(0.6, ["t"]), _measure(0.7, ["t"])]}
        self.assertFalse(self._plateaued(by_cell, rounds=2))
        # At k=1 the round before is the whole look-back.
        rising = {CELL_A: [_measure(0.2, ["x"]), _measure(0.5, ["t"]), _measure(0.6, ["t"])]}
        self.assertTrue(self._plateaued(rising, rounds=1))
        self.assertFalse(self._plateaued(rising, rounds=2))

    def test_the_failing_set_is_compared_as_a_set(self) -> None:
        by_cell = {CELL_A: [_measure(0.5, ["t1", "t2"]), _measure(0.6, ["t2", "t1"]), _measure(0.7, ["t1", "t2", "t1"])]}
        self.assertTrue(self._plateaued(by_cell))

    def test_one_cell_whose_failing_set_changed_is_not_a_plateau(self) -> None:
        by_cell = {
            CELL_A: [_measure(0.5, ["t2"]), _measure(0.6, ["t2"]), _measure(0.7, ["t2"])],
            CELL_B: [_measure(0.5, ["t3"]), _measure(0.6, ["t3"]), _measure(0.7, ["t4"])],
        }
        self.assertFalse(self._plateaued(by_cell))

    def test_each_condition_must_hold_for_every_cell_not_one_or_the_other_per_cell(self) -> None:
        # X is flat on score but fails different tests each round; Y rises but fails the same
        # tests. Each alone would stop; together neither condition holds for every cell.
        x = [_measure(0.5, ["a"]), _measure(0.5, ["b"]), _measure(0.5, ["c"])]
        y = [_measure(0.5, ["t"]), _measure(0.6, ["t"]), _measure(0.7, ["t"])]
        self.assertTrue(self._plateaued({CELL_A: x}))
        self.assertTrue(self._plateaued({CELL_B: y}))
        self.assertFalse(self._plateaued({CELL_A: x, CELL_B: y}))

    def test_a_cell_measured_earlier_but_not_now_does_not_hold_the_plateau_back(self) -> None:
        # Skipped this round (its treatment couldn't run): the rule is over this round's cells.
        history = [
            {CELL_A: _measure(0.5, ["a"]), CELL_B: _measure(0.1, ["b"])},
            {CELL_A: _measure(0.5, ["c"]), CELL_B: _measure(0.2, ["b"])},
            {CELL_A: _measure(0.5, ["d"])},
        ]
        self.assertTrue(judge_module.plateaued(history, 2, 0.01))

    def test_a_cell_without_a_score_this_round_is_never_a_plateau(self) -> None:
        # A provider failure or a missing eval is not evidence that nothing improved.
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.5, 0.5], CELL_B: [0.5, 0.5, None]}))
        failing = {CELL_A: [_measure(0.5, ["t"]), _measure(0.5, ["t"]), _measure(None)]}
        self.assertFalse(self._plateaued(failing))

    def test_a_cell_with_no_score_before_the_window_is_never_a_plateau(self) -> None:
        self.assertFalse(self._plateaued({CELL_A: [None, 0.5, 0.5]}, rounds=2))

    def test_a_cell_with_no_score_in_any_round_of_the_window_is_never_a_plateau(self) -> None:
        # Nothing says the unscored round didn't improve.
        self.assertFalse(self._plateaued({CELL_A: [0.5, None, 0.5]}, rounds=2))
        self.assertFalse(self._plateaued({CELL_A: [0.5, 0.5, None, 0.5]}, rounds=2))
        self.assertTrue(self._plateaued({CELL_A: [0.5, None, 0.5, 0.5]}, rounds=2))

    def test_a_cell_missing_from_the_round_before_has_no_unchanged_failing_set(self) -> None:
        history = [
            {CELL_A: _measure(0.1, ["t"])},
            {CELL_A: _measure(0.5, ["t"])},
            {CELL_A: _measure(0.5, ["t"]), CELL_B: _measure(0.5, ["t"])},
        ]
        self.assertFalse(judge_module.plateaued(history, 2, 0.01))

    def test_a_round_with_no_measured_cell_is_never_a_plateau(self) -> None:
        self.assertFalse(judge_module.plateaued([{}, {}, {}], 2, 0.01))

    def test_measures_come_from_the_round_record_without_skipped_cells(self) -> None:
        record = {
            "cells": [
                {
                    "lane": "A",
                    "instance_id": "i",
                    "status": "tests_below_threshold",
                    "pass_fraction": 0.5,
                    "failing_tests_sha256": "d",
                },
                {"lane": "B", "instance_id": "i", "status": "no_eval"},
                {"lane": "E", "instance_id": "i", "status": "skipped"},
            ]
        }
        self.assertEqual(
            {("A", "i"): judge_module.CellMeasure(0.5, "d"), ("B", "i"): judge_module.CellMeasure(None, None)},
            judge_module.round_measures(record),
        )
        # A boolean is an int in Python, and `true` is not a score: the cell reads as unscored.
        boolean = {"cells": [{"lane": "A", "instance_id": "i", "status": "tests_passed", "pass_fraction": True}]}
        self.assertEqual({("A", "i"): judge_module.CellMeasure(None, None)}, judge_module.round_measures(boolean))
        for unreadable in (None, [], {"cells": "x"}, {"cells": [1]}):
            with self.subTest(record=unreadable):
                self.assertEqual({}, judge_module.round_measures(unreadable))

    def test_the_failing_digest_ignores_order_and_repeats(self) -> None:
        self.assertEqual(judge_module.failing_digest(["b", "a"]), judge_module.failing_digest(["a", "b", "a"]))
        self.assertNotEqual(judge_module.failing_digest(["a"]), judge_module.failing_digest(["a", "b"]))
        self.assertNotEqual(judge_module.failing_digest(["a\nb"]), judge_module.failing_digest(["a", "b"]))


class StopGatePlateauTests(unittest.TestCase):
    """The plateau stop inside the gate: on by default, off at plateau_rounds=0."""

    def _rounds(
        self, run_dir: Path, evals: list[dict], fake: FakeJudge, ceiling: int = 5, lanes=("A", "B"), **gate
    ) -> list[dict]:
        stop_gate = StopGate(judge=Judge(REPO_ROOT, runner=fake), **gate)
        records = []
        for repeat, eval_data in enumerate(evals, start=1):
            for lane in lanes:
                _cell(run_dir, lane, repeat, "inst", eval_data)
            cells = [lanes_module.Cell(lane, repeat, "inst") for lane in lanes]
            records.append(stop_gate.decide(run_dir, repeat, cells, ceiling=ceiling))
        return records

    def _decisions(self, records: list[dict]) -> list[tuple[str, str]]:
        return [(record["decision"], record["reason"]) for record in records]

    def test_by_default_three_flat_rounds_stop_with_no_improvement(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            records = self._rounds(Path(tmp), [FAILING_EVAL] * 3, fake)
        self.assertEqual(
            [("continue", "below_min_repeats"), ("continue", "tests_not_passed"), ("stop", "no_improvement")],
            self._decisions(records),
        )
        self.assertEqual([], fake.calls)
        self.assertEqual(
            {"min_repeats": 2, "pass_fraction": 0.95, "min_score": 7, "plateau_rounds": 2, "plateau_epsilon": 0.01},
            records[-1]["settings"],
        )
        self.assertEqual(
            {judge_module.failing_digest([f"t{n}" for n in range(1, 20)])},
            {cell["failing_tests_sha256"] for cell in records[-1]["cells"]},
        )

    def test_turned_off_the_same_rounds_decide_as_before(self) -> None:
        fake = FakeJudge()
        with tempfile.TemporaryDirectory() as tmp:
            records = self._rounds(Path(tmp), [FAILING_EVAL] * 4, fake, plateau_rounds=0)
        self.assertEqual(
            [("continue", "below_min_repeats")] + [("continue", "tests_not_passed")] * 3,
            self._decisions(records),
        )
        self.assertEqual({"min_repeats": 2, "pass_fraction": 0.95, "min_score": 7}, records[-1]["settings"])
        self.assertEqual(
            {"lane", "instance_id", "judge_id", "pass_fraction", "total_tests", "status"},
            {key for cell in records[-1]["cells"] for key in cell},
        )

    def test_an_improving_series_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            records = self._rounds(Path(tmp), [_eval(10), _eval(12), _eval(14), _eval(16)], FakeJudge())
        self.assertEqual("tests_not_passed", records[-1]["reason"])
        self.assertEqual({"continue"}, {record["decision"] for record in records})

    def test_the_minimum_is_the_larger_of_min_repeats_and_k_plus_one(self) -> None:
        cases = [
            # (min_repeats, plateau_rounds, the round that stops)
            (2, 2, 3),
            (4, 2, 4),
            (1, 1, 2),
            (2, 3, 4),
        ]
        for min_repeats, plateau_rounds, stops_at in cases:
            with self.subTest(min_repeats=min_repeats, plateau_rounds=plateau_rounds), tempfile.TemporaryDirectory() as tmp:
                records = self._rounds(
                    Path(tmp),
                    [FAILING_EVAL] * stops_at,
                    FakeJudge(),
                    ceiling=9,
                    min_repeats=min_repeats,
                    plateau_rounds=plateau_rounds,
                )
                self.assertEqual(["continue"] * (stops_at - 1) + ["stop"], [record["decision"] for record in records])
                self.assertEqual("no_improvement", records[-1]["reason"])

    def test_the_ceiling_is_still_the_reason_at_the_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            records = self._rounds(Path(tmp), [FAILING_EVAL] * 3, FakeJudge(), ceiling=3)
        self.assertEqual(("stop", "ceiling"), (records[-1]["decision"], records[-1]["reason"]))

    def test_the_plateau_never_stands_in_for_the_judge(self) -> None:
        # Tests saturated in every cell: whether to go on is the judge's call, not the plateau's.
        fake = FakeJudge(verdict={"score": 3, "good_enough": False})
        with tempfile.TemporaryDirectory() as tmp:
            records = self._rounds(Path(tmp), [PASSING_EVAL] * 3, fake)
        self.assertEqual(("continue", "judge_not_passed"), (records[-1]["decision"], records[-1]["reason"]))
        self.assertEqual(2, len(fake.calls))  # rounds 2 and 3, one each before the first "no"

    def test_a_missing_earlier_round_record_is_not_a_plateau(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            gate = StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()))
            for repeat in (1, 2, 3):
                for lane in ("A", "B"):
                    _cell(run_dir, lane, repeat, "inst", FAILING_EVAL)
            # Round 2 was never decided, so nothing says what it scored.
            gate.decide(run_dir, 1, [lanes_module.Cell(lane, 1, "inst") for lane in ("A", "B")], ceiling=5)
            record = gate.decide(run_dir, 3, [lanes_module.Cell(lane, 3, "inst") for lane in ("A", "B")], ceiling=5)
        self.assertEqual(("continue", "tests_not_passed"), (record["decision"], record["reason"]))

    def _run_rounds(self, run_dir: Path, per_round: list[dict[str, Any]], ceiling: int = 9, **gate) -> list[dict]:
        """Decide each round, where ``per_round[n]`` maps a lane to its eval, or None for skipped."""
        stop_gate = StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()), **gate)
        records = []
        for repeat, evals in enumerate(per_round, start=1):
            for lane, eval_data in evals.items():
                if eval_data is None:
                    _cell(run_dir, lane, repeat, "inst", None, skipped=True)
                else:
                    _cell(run_dir, lane, repeat, "inst", eval_data)
            cells = [lanes_module.Cell(lane, repeat, "inst") for lane in evals]
            records.append(stop_gate.decide(run_dir, repeat, cells, ceiling=ceiling))
        return records

    def test_the_best_before_the_window_counts_from_the_first_round(self) -> None:
        # 0.9, 0.5, 0.5, 0.85 at k=2: round 1's 0.9 is still the best, so round 4 is flat.
        # A gate that kept only the last k+1 rounds would see 0.5 -> 0.85 and go on.
        with tempfile.TemporaryDirectory() as tmp:
            records = self._run_rounds(
                Path(tmp), [{"A": _eval(18)}, {"A": _eval(10)}, {"A": _eval(10)}, {"A": _eval(17)}], min_repeats=4
            )
        self.assertEqual(("stop", "no_improvement"), (records[-1]["decision"], records[-1]["reason"]))

    def test_the_same_failures_alone_stop_the_run_with_a_cell_past_the_threshold(self) -> None:
        # B's score rises with more passing executions, so the score condition doesn't hold. A
        # passes every test, so it must carry its (empty) failing set for the other to stop it.
        def one_failure(total: int) -> dict:
            return {
                "test_results": [{"name": "f", "status": "failed"}]
                + [{"name": f"p{n}", "status": "passed"} for n in range(total - 1)]
            }

        with tempfile.TemporaryDirectory() as tmp:
            records = self._run_rounds(Path(tmp), [{"A": PASSING_EVAL, "B": one_failure(total)} for total in (4, 5, 6)])
        self.assertEqual([0.75, 0.8, 0.8333], [record["cells"][1]["pass_fraction"] for record in records])
        self.assertEqual(("stop", "no_improvement"), (records[-1]["decision"], records[-1]["reason"]))

    def test_a_cell_skipped_this_round_but_scored_before_does_not_hold_the_plateau_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            records = self._run_rounds(
                Path(tmp),
                [
                    {"A": FAILING_EVAL, "E": _eval(5)},
                    {"A": FAILING_EVAL, "E": _eval(10)},
                    {"A": FAILING_EVAL, "E": None},
                ],
            )
        self.assertEqual("skipped", records[-1]["cells"][1]["status"])
        self.assertEqual(("stop", "no_improvement"), (records[-1]["decision"], records[-1]["reason"]))

    def test_rounds_whose_eval_ran_no_tests_count_as_a_measured_zero(self) -> None:
        # A build that never produced an executable: no test_results, so 0.0 and no failing test.
        no_tests = {"error_code": "copy_executable_failed", "test_results": []}
        with tempfile.TemporaryDirectory() as tmp:
            records = self._run_rounds(
                Path(tmp), [{"A": no_tests}, {"A": {"error_code": "copy_executable_failed"}}, {"A": no_tests}]
            )
        self.assertEqual([0.0, 0.0, 0.0], [record["cells"][0]["pass_fraction"] for record in records])
        self.assertEqual(("stop", "no_improvement"), (records[-1]["decision"], records[-1]["reason"]))

    def test_plateau_settings_out_of_range_are_refused(self) -> None:
        judge = Judge(REPO_ROOT, runner=FakeJudge())
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"plateau_rounds": -1}, "plateau_rounds must be 0 \\(off\\) or more, got -1"),
            ({"plateau_epsilon": 0.0}, "plateau_epsilon must be above 0 and at most 1, got 0.0"),
            ({"plateau_epsilon": -0.5}, "plateau_epsilon must be above 0 and at most 1, got -0.5"),
            ({"plateau_epsilon": 1.01}, "plateau_epsilon must be above 0 and at most 1, got 1.01"),
        )
        for settings, message in cases:
            with self.subTest(**settings), self.assertRaisesRegex(ValueError, message):
                StopGate(judge=judge, **settings)

    def test_epsilon_is_not_checked_when_the_plateau_is_off(self) -> None:
        # Off, it is unused and unrecorded, so an off run can't fail on it.
        gate = StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()), plateau_rounds=0, plateau_epsilon=0.0)
        self.assertEqual({"min_repeats": 2, "pass_fraction": 0.95, "min_score": 7}, gate.settings)

    def test_plateau_settings_at_the_ends_of_their_ranges_are_allowed(self) -> None:
        judge = Judge(REPO_ROOT, runner=FakeJudge())
        self.assertNotIn("plateau_rounds", StopGate(judge=judge, plateau_rounds=0).settings)
        self.assertEqual(1, StopGate(judge=judge, plateau_rounds=1).settings["plateau_rounds"])
        self.assertEqual(1.0, StopGate(judge=judge, plateau_epsilon=1.0).settings["plateau_epsilon"])


class PlateauExperimentTests(unittest.TestCase):
    def _run(self, run_dir: Path, repeats: int, **gate) -> dict:
        comparison = lanes_module.run_experiment(
            run_dir=run_dir,
            instances=["inst-a"],
            adapter_factory=_factory,
            repo_root=REPO_ROOT,
            lanes=["A", "B"],
            repeats=repeats,
            eval_runner=RecordedEvalRunner(lambda _instance_id: FAILING_EVAL),
            stop_gate=StopGate(judge=Judge(REPO_ROOT, runner=FakeJudge()), **gate),
        )
        assert comparison is not None
        return comparison

    def test_every_lane_stops_together_at_the_plateau(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            comparison = self._run(run_dir, repeats=6)
            for lane in ("A", "B"):
                self.assertTrue((run_dir / lane / "r3" / "inst-a" / "inst-a.eval.json").is_file())
                self.assertFalse((run_dir / lane / "r4").exists())
            markdown = lanes_module.render_comparison_markdown(comparison)
        gate = comparison["stop_gate"]
        self.assertEqual((3, 6, "no_improvement"), (gate["repeats_run"], gate["ceiling"], gate["stopped_by"]))
        self.assertEqual([3, 3], [lane["attempts"] for lane in comparison["lanes"]])
        self.assertIn("Ran 3 of at most 6 repeats; stopped by no_improvement", markdown)
        self.assertIn(
            " From round 3 on, a round with a cell below that threshold stops the run (no_improvement) when, "
            "for every cell, its best score rose by less than 1% of the tests over the last 2 rounds, "
            "or when every cell failed the same tests in each of the last 3 rounds.",
            markdown,
        )

    def test_the_markdown_names_the_first_plateau_round_from_min_repeats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            comparison = self._run(Path(tmp), repeats=6, min_repeats=4)
            markdown = lanes_module.render_comparison_markdown(comparison)
        self.assertEqual((4, "no_improvement"), (comparison["stop_gate"]["repeats_run"], comparison["stop_gate"]["stopped_by"]))
        self.assertIn(" From round 4 on, a round with a cell below", markdown)

    def test_a_small_epsilon_is_not_printed_as_zero(self) -> None:
        sentence = lanes_module._plateau_sentence({"min_repeats": 2, "plateau_rounds": 2, "plateau_epsilon": 0.0001})
        self.assertIn("by less than 0.01% of the tests", sentence)

    def test_turned_off_the_run_goes_to_the_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            comparison = self._run(Path(tmp), repeats=4, plateau_rounds=0)
            markdown = lanes_module.render_comparison_markdown(comparison)
        self.assertEqual((4, "ceiling"), (comparison["stop_gate"]["repeats_run"], comparison["stop_gate"]["stopped_by"]))
        self.assertNotIn("no_improvement", markdown)
        self.assertNotIn("over the last", markdown)


if __name__ == "__main__":
    unittest.main()
