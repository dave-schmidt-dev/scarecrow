"""Archive reports and titles on recording-sized input, through the real child.

The snapshot here is about the size of a real hour-long recording with word
timings. The archive child runs in a thread over a real pipe with a fake
llama.cpp model, so the request, grammar and output path match production.
"""

import json
import logging
import multiprocessing
import os
import random
import threading
from contextlib import suppress
from pathlib import Path

import pytest
from llama_cpp.llama_grammar import json_schema_to_gbnf

from scarecrow import archive_model_worker
from scarecrow.live_summary_child import SpawnedChild
from scarecrow.native_runtime import archive_requests
from scarecrow.recording_autoname import title_result
from scarecrow.report_templates.render import render_report
from scarecrow.summarizer import backends
from tests.test_archive_component_jobs import fixture
from tests.test_report_jobs import command, request, terminal

VOCAB = ["the", "team", "agreed", "to", "ship", "the", "quarterly", "budget"]
VOCAB += ["review", "next", "week", "while", "engineering", "finishes", "migration"]


def recording_sized(session, events=300):
    """Write a synthetic transcript; 300 events stay under 1 MiB, 400 pass it."""
    rng = random.Random(7)
    lines = []
    for index in range(events):
        start = index * 6.0
        words = [rng.choice(VOCAB) for _ in range(28)]
        lines.append(
            {
                "type": "transcript",
                "text": " ".join(words),
                "source": "mic" if index % 2 else "sys",
                "elapsed": start,
                "timestamp": f"10:{int(start // 60) % 60:02d}:{int(start) % 60:02d}",
                "speaker": f"Speaker {index % 4}",
                "segment_id": "seg1",
                "words": [
                    [round(start + k * 0.2, 3), round(start + k * 0.2 + 0.18, 3), w]
                    for k, w in enumerate(words)
                ],
            }
        )
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines)
    )


class FakeLlama:
    """Stands in for ``llama_cpp.Llama``; records each chat completion request."""

    def __init__(self, content, finish_reason="stop", error=None):
        self.content = content
        self.finish_reason = finish_reason
        self.error = error
        self.calls = []

    def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {
            "choices": [
                {
                    "message": {"content": self.content},
                    "finish_reason": self.finish_reason,
                }
            ],
            "usage": {},
        }


class ThreadChild(SpawnedChild):
    """The real parent transport and ``_archive_child``, with a thread for a process."""

    def __init__(self, payload, context_size):
        self._conn, child_conn = multiprocessing.Pipe()
        self._thread = threading.Thread(
            target=archive_model_worker._archive_child,
            args=(child_conn, "", payload, context_size),
            daemon=True,
        )
        self._thread.start()
        self._ready = False
        self.on_ready = None
        self.last_completion_metadata = {}
        self.context_size = context_size

    def terminate_and_reap(self, timeout):
        with suppress(OSError):
            self._conn.send(("stop",))
        self._thread.join(timeout)
        self._conn.close()
        return not self._thread.is_alive()


@pytest.fixture
def model(monkeypatch):
    """Route the archive child to a fake model and keep this process's priority."""
    holder = {}
    monkeypatch.setattr(os, "nice", lambda _n: 0)

    def load(_path, ctx_size):
        holder["ctx_size"] = ctx_size
        return holder["llm"]

    monkeypatch.setattr(backends, "_load_model", load)
    return holder


def runtime_with_child(tmp_path, children):
    runtime, _capture, session = fixture(tmp_path)
    recording_sized(session)

    def factory(job, context_size):
        child = ThreadChild(job.to_payload(), context_size)
        children.append(child)
        return child

    runtime._archive_model_child_factory = factory
    return runtime, session


def report_output(runtime, session):
    entry = runtime.document_store.snapshot_for_job(session.name, 0)[
        "effective_transcript"
    ][0]
    return json.dumps(
        {
            "sections": [
                {
                    "id": "summary",
                    "claims": [
                        {
                            "text": entry["text"],
                            "source_refs": [entry["entry_id"]],
                            "owner": None,
                        }
                    ],
                }
            ]
        }
    )


def test_recording_sized_report_is_admitted_and_parsed_through_child(tmp_path, model):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    try:
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        size = len(snapshot.canonical_json)
        # The old gate allowed (16384 - 4096 - 512) * 4 bytes of snapshot.
        assert 800_000 < size <= 1_048_576
        assert size > (16384 - 4096 - 512) * 4
        model["llm"] = FakeLlama(report_output(runtime, session))
        reply = command(runtime, "recording_report_submit", request(runtime, session))
        assert reply.ok, reply.error
        final = terminal(runtime).payload
        assert final["state"] == "completed", final["error"]
        frozen = json.loads(runtime._archive_jobs["report1"]["raw"])
        system, prompt = archive_requests.model_request(frozen)
        assert 16384 < frozen["context_size"] <= archive_requests.MAX_ARCHIVE_CONTEXT
        assert frozen["context_size"] >= len(system + prompt) // 4
        assert children[0].context_size == frozen["context_size"]
        assert model["ctx_size"] == frozen["context_size"]
        (call,) = model["llm"].calls
        assert call["response_format"] == {
            "type": "json_object",
            "schema": archive_requests.response_schema(frozen),
        }
        assert call["messages"][-1] == {"role": "user", "content": prompt}
        report = (session / final["artifact"]["relative_path"]).read_text()
        assert "## Summary" not in report.split("\n", 1)[0]
        assert final["artifact"]["source_refs"]
    finally:
        runtime.shutdown()


def test_recording_sized_title_is_parsed_through_child(tmp_path, model):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
    model["llm"] = FakeLlama('{"title": "Quarterly Budget Review Plan"}')
    try:
        runtime.admit_archive_job(
            recording_id=session.name,
            expected_revision=0,
            intent_id="title1",
            kind="title",
            system="Return one descriptive local title.",
            template={"title_contract": 1, "date": "2026-10-18"},
            expected_source_sha256=snapshot["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
        )
        runtime.start_archive_job("title1")
        status = terminal_job(runtime, "title1")
        assert status["state"] == "completed", status["error"]
        result = json.loads(Path(status["result_path"]).read_text())
        assert result["title"]["display_title"] == (
            "2026-10-18 Quarterly Budget Review Plan"
        )
        (call,) = model["llm"].calls
        assert call["response_format"]["schema"]["required"] == ["title"]
        assert 16384 < children[0].context_size <= 131072
    finally:
        runtime.shutdown()


def terminal_job(runtime, intent):
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = runtime.archive_job_status(intent)
        if status["state"] not in {"running", "admitted"}:
            return status
        time.sleep(0.01)
    raise AssertionError("archive job did not finish")


@pytest.mark.parametrize(
    ("llm", "code"),
    [
        (FakeLlama("not JSON"), "archive_output_invalid_json"),
        (
            FakeLlama('{"sections": [', finish_reason="length"),
            "archive_output_truncated",
        ),
        (
            FakeLlama("", error=ValueError("Requested tokens exceed context window")),
            "archive_context_overflow",
        ),
    ],
)
def test_run_failure_surfaces_bounded_reason_and_logs(
    tmp_path, model, caplog, llm, code
):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    model["llm"] = llm
    try:
        with caplog.at_level(logging.WARNING, "scarecrow.native_runtime.archive_jobs"):
            command(runtime, "recording_report_submit", request(runtime, session))
            final = terminal(runtime).payload
        assert (final["state"], final["error"]) == ("failed", code)
        (record,) = [r for r in caplog.records if code in r.getMessage()]
        assert record.levelno == logging.WARNING
        assert "budget" not in record.getMessage()
        assert "not JSON" not in record.getMessage()
    finally:
        runtime.shutdown()


def test_model_load_failure_is_named(tmp_path, monkeypatch):
    def broken(_path, _ctx):
        raise RuntimeError("Metal device lost")

    monkeypatch.setattr(os, "nice", lambda _n: 0)
    monkeypatch.setattr(backends, "_load_model", broken)
    runtime, session = runtime_with_child(tmp_path, [])
    try:
        command(runtime, "recording_report_submit", request(runtime, session))
        assert terminal(runtime).payload["error"] == "archive_model_load_failed"
    finally:
        runtime.shutdown()


def test_admission_capacity_reason_reaches_the_bridge(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(archive_requests, "MAX_ARCHIVE_CONTEXT", 8192)
    runtime, session = runtime_with_child(tmp_path, [])
    try:
        with caplog.at_level(logging.WARNING, "scarecrow.native_runtime.archive_jobs"):
            reply = command(
                runtime, "recording_report_submit", request(runtime, session)
            )
        assert not reply.ok
        assert reply.error == "archive_context_capacity"
        assert any("archive_context_capacity" in r.getMessage() for r in caplog.records)
    finally:
        runtime.shutdown()


def test_input_cap_still_rejects_oversized_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_requests, "MAX_ARCHIVE_INPUT_BYTES", 1_048_576)
    runtime, _capture, session = fixture(tmp_path)
    recording_sized(session, events=400)
    try:
        assert (
            len(runtime.document_store.snapshot_for_job(session.name, 0).canonical_json)
            > 1_048_576
        )
        reply = command(runtime, "recording_report_submit", request(runtime, session))
        assert reply.error == "archive_input_capacity"
    finally:
        runtime.shutdown()


def test_input_cap_rejects_an_intent_over_the_value_limit(tmp_path, monkeypatch):
    from scarecrow.native_runtime import archive_component_jobs

    monkeypatch.setattr(archive_component_jobs, "MAX_VALUE_BYTES", 1_048_576)
    runtime, _capture, session = fixture(tmp_path)
    recording_sized(session, events=400)
    try:
        reply = command(runtime, "recording_report_submit", request(runtime, session))
        assert reply.error == "archive_input_capacity"
        assert not runtime._archive_jobs
    finally:
        runtime.shutdown()


def test_title_runs_on_a_snapshot_past_one_mebibyte(tmp_path, model):
    """Regression: a 75-minute call (1.4 MiB snapshot) was refused a title."""
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    recording_sized(session, events=400)
    snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
    assert len(snapshot.canonical_json) > 1_048_576
    model["llm"] = FakeLlama('{"title": "Quarterly Budget Review Plan"}')
    try:
        runtime.admit_archive_job(
            recording_id=session.name,
            expected_revision=0,
            intent_id="title-long",
            kind="title",
            system="Return one descriptive local title.",
            template={"title_contract": 1, "date": "2026-11-16"},
            expected_source_sha256=snapshot["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
        )
        runtime.start_archive_job("title-long")
        status = terminal_job(runtime, "title-long")
        assert status["state"] == "completed", status["error"]
        result = json.loads(Path(status["result_path"]).read_text())
        assert result["title"]["display_title"] == (
            "2026-11-16 Quarterly Budget Review Plan"
        )
    finally:
        runtime.shutdown()


def test_response_schemas_compile_to_llama_grammar(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        command(runtime, "recording_report_submit", request(runtime, session))
        frozen = json.loads(runtime._archive_jobs["report1"]["raw"])
    finally:
        runtime.shutdown()
    report = archive_requests.response_schema(frozen)
    assert (
        "summary"
        in report["properties"]["sections"]["items"]["properties"]["id"]["enum"]
    )
    title = archive_requests.response_schema(
        {"kind": "title", "template": {"title_contract": 1, "date": "2026-10-18"}}
    )
    legacy = archive_requests.response_schema(
        {"kind": "report", "template": {"name": "legacy"}}
    )
    assert legacy is None
    for schema in (report, title):
        assert "root ::=" in json_schema_to_gbnf(json.dumps(schema))
    # Grammar-shaped output still satisfies the existing strict parsers.
    snapshot = frozen["snapshot"]
    entry = snapshot["effective_transcript"][0]
    text = json.dumps(
        {
            "sections": [
                {
                    "id": "summary",
                    "claims": [
                        {
                            "text": entry["text"],
                            "source_refs": [entry["entry_id"]],
                            "owner": None,
                        }
                    ],
                }
            ]
        }
    )
    from scarecrow.report_templates.jobs import validate_frozen

    _content, _warnings, refs = render_report(
        snapshot, validate_frozen(frozen["template"])["definition"], text
    )
    assert refs == [entry["entry_id"]]
    assert title_result(
        '{"title": "Synthetic Budget Review"}',
        {"title_contract": 1, "date": "2026-10-18"},
    )["title"] == ("Synthetic Budget Review")


def test_failure_code_never_returns_exception_text():
    code = archive_requests.failure_code
    assert (
        code(json.JSONDecodeError("x", "doc", 0), "d") == "archive_output_invalid_json"
    )
    assert code(TimeoutError(), "d") == "archive_timeout"
    assert (
        code(RuntimeError("live summary child failed: archive_output_truncated"), "d")
        == "archive_output_truncated"
    )
    assert code(RuntimeError("live summary child failed: secret words"), "d") == "d"
    assert code(ValueError("the quarterly budget was cut"), "d") == "d"
    assert code(ValueError("archive_context_capacity"), "d") == (
        "archive_context_capacity"
    )
    assert code(KeyError("title"), "d") == "d"
