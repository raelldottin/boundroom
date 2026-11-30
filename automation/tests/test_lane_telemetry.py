"""Lane telemetry's rules and the telemetry handle's lane pieces (SPEC-014 RA-LANE-009).

The rules in ``lane_telemetry`` are pure, so they are judged by their return values. The handle's
new pieces, an open span ended later in a context of its own, a gauge, and a hidden path, are
judged by what file mode writes: the spans and metrics files.
"""

from __future__ import annotations

import contextvars
import dataclasses
import json
import threading
import time
import typing
from pathlib import Path
from unittest import mock

import pytest

from automation.supervisor import lane_admission, lane_recovery, lane_telemetry, telemetry, telemetry_metrics
from automation.supervisor.telemetry_settings import resolve
from automation.tests.test_telemetry_exporter import Sink

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-11-29T00:00:00Z"


def record(**changes) -> lane_recovery.AttemptRecord:
    base = lane_recovery.AttemptRecord(
        slice_id="s",
        attempt_id="s-1",
        run_id="r",
        base_sha="a" * 40,
        worktree=Path("/lanes/s-1"),
        branch="boundroom/lane/s-1",
        integration_ref="refs/heads/main",
        started_at=NOW,
        recorded_head="a" * 40,
    )
    return dataclasses.replace(base, **changes)


def integrated(method: str, outcome: str | None) -> lane_recovery.Integration:
    return lane_recovery.Integration(
        lane_recovery.IntegrationMethod(method), NOW, None if outcome is None else lane_recovery.IntegrationOutcome(outcome)
    )


def closed(status: str) -> lane_recovery.Closure:
    return lane_recovery.Closure(status, "why", NOW)


# --- the rules -----------------------------------------------------------------------------------------


class TestAdmissionResults:
    def test_an_admission_counts_its_holds_by_reason(self):
        held = (
            lane_admission.Hold("c", "overlap", "a"),
            lane_admission.Hold("d", "held", "c"),
            lane_admission.Hold("e", "overlap", "b"),
            lane_admission.Hold("f", "ceiling"),
        )
        assert lane_telemetry.hold_results(held) == {"overlap": 2, "held": 1, "ceiling": 1}

    def test_an_admission_that_holds_nothing_has_no_hold_points(self):
        assert lane_telemetry.hold_results(()) == {}

    def test_every_result_is_in_the_catalogue_vocabulary_and_every_hold_reason_has_one(self):
        reasons = typing.get_args(lane_admission.HoldReason)
        assert telemetry_metrics.ADMISSION_RESULTS == ("admitted", *reasons)


class TestPeaks:
    @pytest.mark.parametrize(
        ("peaks", "in_flight", "raised"),
        [
            ({}, {"slice": 1, "child": 0}, {"slice": 1}),
            ({"slice": 2}, {"slice": 2, "child": 0}, {}),
            ({"slice": 2}, {"slice": 1, "child": 2}, {"child": 2}),
            ({"slice": 1, "child": 1}, {"slice": 2, "child": 3}, {"slice": 2, "child": 3}),
        ],
    )
    def test_only_a_count_above_the_peak_so_far_raises_it(self, peaks, in_flight, raised):
        assert lane_telemetry.raised_peaks(peaks, in_flight) == raised


class TestLaneEnd:
    def test_a_lane_that_landed_by_a_fast_forward(self):
        end = lane_telemetry.lane_end(record(integration=integrated("fast_forward", "landed"), closure=closed("done")))
        assert end == lane_telemetry.LaneEnd(
            {"outcome": "done", "integration": "fast_forward", "integration_outcome": "landed", "attempt_id": "s-1"}
        )

    def test_a_merge_refused_fails_the_lane_with_its_reason_code(self):
        end = lane_telemetry.lane_end(
            record(integration=integrated("merge", "refused"), closure=closed("failed")),
            reason_code="lane_integration_conflict",
        )
        assert end.attributes == {
            "outcome": "failed",
            "integration": "merge",
            "integration_outcome": "refused",
            "attempt_id": "s-1",
            "reason_code": "lane_integration_conflict",
        }
        assert end.error == "lane_integration_conflict"

    def test_a_lane_whose_failure_the_queue_refused_is_failed_though_its_record_stays_open(self):
        end = lane_telemetry.lane_end(record(), reason_code="supervisor_error")
        assert (end.attributes["outcome"], end.attributes["integration"], end.error) == ("failed", "none", "supervisor_error")

    def test_a_slice_refused_before_its_claim_has_no_attempt(self):
        assert lane_telemetry.lane_end(None) == lane_telemetry.LaneEnd({"outcome": "refused", "integration": "none"})

    def test_an_open_record_with_no_failure_is_unrecorded(self):
        assert lane_telemetry.lane_end(record()).attributes["outcome"] == "unrecorded"

    def test_a_blocked_child_carries_its_decision_as_reason_but_no_error(self):
        end = lane_telemetry.lane_end(record(), queue_status="blocked", reason_code="stop_blocked")
        assert (end.attributes["outcome"], end.attributes["reason_code"], end.error) == ("blocked", "stop_blocked", None)

    def test_an_interrupted_lane_is_an_error_and_keeps_an_integration_that_never_finished(self):
        end = lane_telemetry.lane_end(record(integration=integrated("merge", None)), queue_status="interrupted")
        assert end.attributes == {"outcome": "interrupted", "integration": "merge", "attempt_id": "s-1"}
        assert end.error == "interrupted"

    def test_a_reason_that_isnt_a_code_never_reaches_the_span(self):
        end = lane_telemetry.lane_end(record(closure=closed("failed")), reason_code="see /home/someone/x")
        assert end.attributes["reason_code"] == "error"

    def test_a_child_lane_names_itself_and_its_parent(self):
        assert lane_telemetry.child_lane_start("p.c", "c", "p-1.c", "p-1") == {
            "slice_id": "p.c",
            "lane_kind": "child",
            "child_id": "c",
            "attempt_id": "p-1.c",
            "parent_attempt_id": "p-1",
        }
        assert lane_telemetry.slice_lane_start("p") == {"slice_id": "p", "lane_kind": "slice"}


# --- the handle -------------------------------------------------------------------------------------------


def file_handle(tmp_path: Path) -> telemetry.Telemetry:
    settings = resolve(flags={"telemetry": "file", "telemetry_file_dir": str(tmp_path / "out")}, environ={}, operator_file=None)
    handle = telemetry.configure(settings, repo_root=REPO_ROOT, run_id="lanes-1", service_version="0.0.0")
    assert handle.enabled
    return handle


def written(tmp_path: Path, suffix: str) -> list[dict]:
    (path,) = (tmp_path / "out").glob(f"*.{suffix}.jsonl")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TestOpenSpans:
    def test_spans_in_two_interleaved_contexts_sit_under_the_parent_each_was_given(self, tmp_path):
        handle = file_handle(tmp_path)
        with handle.span("boundroom.lanes.run") as lanes:
            first, second = contextvars.copy_context(), contextvars.copy_context()
            one = handle.open("boundroom.lane", first, lanes, slice_id="one")
            two = handle.open("boundroom.lane", second, lanes, slice_id="two")
            # A child's context is copied from the controller's, where neither lane is current.
            child_context = contextvars.copy_context()
            child = handle.open("boundroom.lane", child_context, one, slice_id="one.c")
            # The lanes take turns, as the controller drives them.
            first.run(handle.mark, "boundroom.claim", slice_id="one")
            second.run(handle.mark, "boundroom.claim", slice_id="two")
            child_context.run(handle.mark, "boundroom.agent_session", slice_id="one.c")
            handle.close(child, outcome="done")
            handle.close(two, "lane_integration_conflict", outcome="failed")
            handle.close(one, outcome="done")
            handle.close(one, outcome="closed twice")  # a second close does nothing
        assert handle.flush()

        spans = written(tmp_path, "spans")
        by_id = {span["span_id"]: span for span in spans}

        def parent(span: dict) -> str:
            above = by_id.get(span["parent_span_id"])
            return f"{above['name']}:{above['attributes'].get('slice_id', '')}" if above else "-"

        tree = sorted((span["name"], span["attributes"].get("slice_id", ""), parent(span)) for span in spans)
        assert tree == [
            ("boundroom.agent_session", "one.c", "boundroom.lane:one.c"),
            ("boundroom.claim", "one", "boundroom.lane:one"),
            ("boundroom.claim", "two", "boundroom.lane:two"),
            ("boundroom.lane", "one", "boundroom.lanes.run:"),
            ("boundroom.lane", "one.c", "boundroom.lane:one"),
            ("boundroom.lane", "two", "boundroom.lanes.run:"),
            ("boundroom.lanes.run", "", "-"),
        ]
        lanes_by_slice = {span["attributes"]["slice_id"]: span for span in spans if span["name"] == "boundroom.lane"}
        assert lanes_by_slice["one"]["attributes"]["outcome"] == "done"
        assert (lanes_by_slice["two"]["status"], lanes_by_slice["two"]["status_description"]) == (
            "ERROR",
            "lane_integration_conflict",
        )
        assert lanes_by_slice["one"]["status"] == "UNSET"

    def test_an_sdk_error_starting_or_ending_a_lane_span_is_said_and_never_raised(self, tmp_path, capsys):
        handle = file_handle(tmp_path)

        class Broken:
            def set_attribute(self, key, value):
                raise RuntimeError("the SDK broke")

        handle.close(telemetry.OpenSpan(Broken(), contextvars.copy_context()), "failed", outcome="failed")
        with mock.patch.object(handle._logfire, "span", side_effect=RuntimeError("the SDK broke")):  # the SDK is the boundary
            assert handle.open("boundroom.lane", contextvars.copy_context(), None, slice_id="s") is None
        err = capsys.readouterr().err
        assert "a lane span was not ended" in err and "span boundroom.lane was not started" in err
        handle.flush()

    def test_with_telemetry_off_open_returns_nothing_and_close_does_nothing(self):
        handle = telemetry.configure(resolve(environ={}, operator_file=None), repo_root=REPO_ROOT, run_id="off")
        opened = handle.open("boundroom.lane", contextvars.copy_context(), None, slice_id="s")
        assert opened is None
        handle.close(opened, "failed", outcome="failed")


class TestHiddenPaths:
    def test_a_hidden_path_reads_as_its_label_in_every_string_attribute(self, tmp_path):
        handle = file_handle(tmp_path)
        lanes = tmp_path / "state" / "lanes" / "0123"
        handle.hide_path(lanes, "<lane-root>")
        with handle.span("boundroom.run", where=f"{lanes}/a-1") as root:
            handle.mark("boundroom.decision", reason=f"Missing handoff artifact at {lanes}/a-1/h.json", changed_file_count=1)
            handle.annotate(root, exit_code=2, note=str(lanes))
            opened = handle.open("boundroom.lane", contextvars.copy_context(), root, slice_id="s")
            handle.close(opened, outcome="failed", detail=f"{lanes}/x")
        assert handle.flush()
        text = next((tmp_path / "out").glob("*.spans.jsonl")).read_text(encoding="utf-8")
        assert str(lanes) not in text
        spans = {span["name"]: span["attributes"] for span in written(tmp_path, "spans")}
        assert spans["boundroom.decision"]["reason"] == "Missing handoff artifact at <lane-root>/a-1/h.json"
        assert spans["boundroom.decision"]["changed_file_count"] == 1
        assert (spans["boundroom.run"]["where"], spans["boundroom.run"]["note"]) == ("<lane-root>/a-1", "<lane-root>")
        assert spans["boundroom.lane"]["detail"] == "<lane-root>/x"

    def test_a_path_reached_through_a_symlink_is_hidden_in_both_spellings_and_inside_lists(self, tmp_path):
        handle = file_handle(tmp_path)
        real = tmp_path / "real-state"
        real.mkdir()
        linked = tmp_path / "linked-state"
        linked.symlink_to(real)
        handle.hide_path(linked, "<lane-root>")
        with handle.span("boundroom.run", given=f"{linked}/a", resolved=f"{real.resolve()}/b", many=[f"{linked}/c", "d"]):
            pass
        assert handle.flush()
        (run,) = written(tmp_path, "spans")
        assert (run["attributes"]["given"], run["attributes"]["resolved"]) == ("<lane-root>/a", "<lane-root>/b")
        assert json.loads(run["attributes"]["many"]) == ["<lane-root>/c", "d"]  # Logfire writes a list as JSON
        text = next((tmp_path / "out").glob("*.spans.jsonl")).read_text(encoding="utf-8")
        assert str(real.resolve()) not in text and str(linked) not in text


class TestGauge:
    def test_a_gauge_writes_the_last_value_set_for_each_kind(self, tmp_path):
        handle = file_handle(tmp_path)
        with handle.span("boundroom.run"):
            handle.metric("boundroom.lanes.peak", 1, kind="slice")
            handle.metric("boundroom.lanes.peak", 2, kind="slice")
            handle.metric("boundroom.lanes.peak", 3, kind="child")
            handle.metric("boundroom.lanes.admission", 2, result="admitted")
            handle.metric("boundroom.lanes.admission", 1, result="made-up")
        assert handle.flush()
        lines = written(tmp_path, "metrics")
        gauge = {line["attributes"]["kind"]: line for line in lines if line["name"] == "boundroom.lanes.peak"}
        assert {kind: (line["kind"], line["unit"], line["value"]) for kind, line in gauge.items()} == {
            "slice": ("gauge", "{lane}", 2),
            "child": ("gauge", "{lane}", 3),
        }
        admissions = {
            line["attributes"]["result"]: line["value"] for line in lines if line["name"] == "boundroom.lanes.admission"
        }
        assert admissions == {"admitted": 2, "other": 1}

    def test_an_observable_gauge_reads_its_source_when_collected_and_bounds_its_attributes(self, tmp_path):
        handle = file_handle(tmp_path)
        now = {"slice": 2, "child": 1}
        handle.observe(
            "boundroom.lanes.active", lambda: [(count, {"kind": kind}) for kind, count in now.items()] + [(9, {"kind": "x"})]
        )
        now = {"slice": 0, "child": 0}  # what it reads at the flush is what it reports
        assert handle.flush()
        points = {
            line["attributes"]["kind"]: (line["kind"], line["value"])
            for line in written(tmp_path, "metrics")
            if line["name"] == "boundroom.lanes.active"
        }
        assert points == {"slice": ("observable_gauge", 0), "child": ("observable_gauge", 0), "other": ("observable_gauge", 9)}

    def test_a_source_that_raises_records_nothing_and_a_counter_cant_be_observed(self, tmp_path, capsys):
        handle = file_handle(tmp_path)

        def broken():
            raise RuntimeError("no reading")

        handle.observe("boundroom.lanes.active", broken)
        handle.observe("boundroom.lanes.admission", lambda: [(1, {})])
        handle.metric("boundroom.lanes.active", 1, kind="slice")  # an observable gauge isn't recorded
        assert handle.flush()
        err = capsys.readouterr().err
        assert "metric boundroom.lanes.admission was not registered" in err
        assert "metric boundroom.lanes.active was not recorded" in err
        assert list((tmp_path / "out").glob("*.metrics.jsonl")) == []


class TestLiveExport:
    def test_file_mode_writes_the_live_instruments_at_each_change_and_everything_at_flush(self, tmp_path):
        handle = file_handle(tmp_path)
        now = {"slice": 0}
        handle.observe("boundroom.lanes.active", lambda: [(count, {"kind": kind}) for kind, count in now.items()])
        handle.start_live(("boundroom.lanes.active", "boundroom.lanes.peak"))
        with handle.span("boundroom.run"):
            now = {"slice": 2}
            handle.metric("boundroom.lanes.peak", 2, kind="slice")
            handle.metric("boundroom.runs", entry="run_lanes", outcome="ok")
            handle.live_changed()
            now = {"slice": 1}
            handle.live_changed()
            now = {"slice": 0}
        assert handle.flush()
        lines = written(tmp_path, "metrics")
        live = [(line["name"], line["value"]) for line in lines if line.get("live")]
        # Two exports, each of the two live instruments, in the SDK's order within an export.
        assert sorted(live) == [
            ("boundroom.lanes.active", 1),
            ("boundroom.lanes.active", 2),
            ("boundroom.lanes.peak", 2),
            ("boundroom.lanes.peak", 2),
        ]
        assert [value for name, value in live if name == "boundroom.lanes.active"] == [2, 1]
        final = {line["name"]: line["value"] for line in lines if not line.get("live")}
        assert final == {"boundroom.lanes.active": 0, "boundroom.lanes.peak": 2, "boundroom.runs": 1}
        assert all(set(line) - {"live"} == set(lines[-1]) for line in lines)  # the same fields, and live only on live lines

    def test_without_start_live_a_change_writes_nothing_until_flush(self, tmp_path):
        handle = file_handle(tmp_path)
        handle.metric("boundroom.lanes.peak", 1, kind="slice")
        handle.live_changed()
        assert list((tmp_path / "out").glob("*.metrics.jsonl")) == []
        assert handle.flush()
        assert [line.get("live") for line in written(tmp_path, "metrics")] == [None]

    def test_with_telemetry_off_live_export_does_nothing(self, tmp_path):
        handle = telemetry.configure(resolve(environ={}, operator_file=None), repo_root=REPO_ROOT, run_id="off")
        handle.observe("boundroom.lanes.active", lambda: [(1, {"kind": "slice"})])
        handle.start_live(("boundroom.lanes.active",))
        handle.live_changed()
        assert handle.export_live() and handle.flush()
        assert list(tmp_path.iterdir()) == []

    def test_a_live_export_that_cant_write_is_said_and_never_raised(self, tmp_path, capsys):
        handle = file_handle(tmp_path)
        handle.metric("boundroom.lanes.peak", 1, kind="slice")
        handle.start_live(("boundroom.lanes.peak",))
        (tmp_path / "out").mkdir(parents=True, exist_ok=True)
        (tmp_path / "out" / "lanes-1.metrics.jsonl").mkdir()  # a directory where the file goes
        assert handle.export_live() is False
        assert handle.export_live(quiet=True) is False
        assert capsys.readouterr().err.count("a live metrics export failed") == 1
        handle.flush()

    def test_otlp_mode_sends_the_live_instruments_from_a_thread_when_woken_and_stops_at_flush(self, sink):
        settings = resolve(flags={"telemetry": "otlp", "telemetry_endpoint": sink.url}, environ={}, operator_file=None)
        handle = telemetry.configure(settings, repo_root=REPO_ROOT, run_id="live")
        now = {"slice": 2}
        handle.observe("boundroom.lanes.active", lambda: [(count, {"kind": kind}) for kind, count in now.items()])
        handle.metric("boundroom.runs", entry="run_lanes", outcome="ok")
        handle.start_live(("boundroom.lanes.active",), interval_seconds=3600)  # only a wake sends, in this test
        handle.live_changed()
        sent = wait_for_metrics(sink, 1)
        assert metric_values(sent[0]) == {("boundroom.lanes.active", "slice"): 2}  # the live instrument, and only it
        now = {"slice": 0}
        assert handle.flush()
        sent = wait_for_metrics(sink, 2)
        assert len(sent) == 2
        assert metric_values(sent[1]) == {("boundroom.lanes.active", "slice"): 0, ("boundroom.runs", ""): 1}
        assert telemetry.LIVE_THREAD not in {thread.name for thread in threading.enumerate()}  # the flush stopped it
        handle.live_changed()  # after the flush, nothing more is sent
        assert len([path for path, _, _ in sink.received if path == "/v1/metrics"]) == 2

    def test_otlp_mode_sends_on_its_timer_too(self, sink):
        settings = resolve(flags={"telemetry": "otlp", "telemetry_endpoint": sink.url}, environ={}, operator_file=None)
        handle = telemetry.configure(settings, repo_root=REPO_ROOT, run_id="timer")
        handle.observe("boundroom.lanes.active", lambda: [(1, {"kind": "child"})])
        handle.start_live(("boundroom.lanes.active",), interval_seconds=0.01)
        assert len(wait_for_metrics(sink, 2)) >= 2  # two exports, with no change to wake it
        assert handle.flush()


@pytest.fixture
def sink():
    server = Sink()
    yield server
    server.close()


def wait_for_metrics(sink, count: int) -> list[bytes]:
    """The metric requests the sink received, once there are *count*; a barrier on what the server saw, bounded."""
    deadline = time.monotonic() + 60
    while True:
        sent = [body for path, _, body in list(sink.received) if path == "/v1/metrics"]
        if len(sent) >= count or time.monotonic() > deadline:
            return sent
        time.sleep(0.01)


def metric_values(body: bytes) -> dict[tuple[str, str], float]:
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

    request = ExportMetricsServiceRequest()
    request.ParseFromString(body)
    values: dict[tuple[str, str], float] = {}
    for resource_metrics in request.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                points = metric.gauge.data_points if metric.HasField("gauge") else metric.sum.data_points
                for point in points:
                    kind = next((item.value.string_value for item in point.attributes if item.key == "kind"), "")
                    values[(metric.name, kind)] = point.as_double or point.as_int
    return values
