"""Command response naming and capture/status telemetry reporting."""

from __future__ import annotations

import time
from dataclasses import replace

from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeErrorCode,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import (
    FakeCapture,
    _batch_snapshot,
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    command,
)


class _LossyBatch(_HeadlessBatch):
    """A batch whose real ``BatchSnapshot`` carries a nonzero loss ledger."""

    @property
    def snapshot(self):
        snapshot = _batch_snapshot()
        return replace(
            snapshot,
            loss=replace(snapshot.loss, timeout_drops=2, dropped_audio_seconds=3.5),
        )


class _LedgerlessBatch(_HeadlessBatch):
    """A batch that keeps no loss ledger at all."""

    @property
    def snapshot(self):
        raise AttributeError("no snapshot")


def _telemetry_with(tmp_path, batch) -> dict:
    tmp_path.mkdir()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: _HeadlessSession(tmp_path),
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: batch,
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok
    return runtime.dispatch(command("status")).payload["telemetry"]


def test_response_names_the_command_it_answers() -> None:
    """Replies carry their originating command so a client never has to guess.

    Without this the Mac client sniffs the payload's shape to decide what a
    reply is, so any command whose payload is empty -- or that failed, and so
    has no payload at all -- becomes an anonymous ``command_response``.  A
    failed ``annotations`` reply then looks exactly like a failed ``pause``,
    and the annotation pane's in-flight request is never released.
    """
    runtime = RuntimeCoordinator(capture=FakeCapture())

    ok = runtime.dispatch(command("start", session="a"))
    assert ok.ok is True
    assert ok.command == "start"
    assert ok.to_message()["command"] == "start"

    # A rejected command still names itself.
    refused = runtime.dispatch(command("annotations"))
    assert refused.ok is False
    assert refused.command == "annotations"
    assert refused.to_message()["command"] == "annotations"


def test_unparseable_command_response_still_names_what_was_attempted() -> None:
    """Even a frame that fails validation reports the command it claimed to be.

    The client correlates on ``request_id``; naming the command as well keeps
    an unroutable error attributable instead of anonymous.
    """
    runtime = RuntimeCoordinator(capture=FakeCapture())
    response = runtime.dispatch({"command": "annotations", "request_id": "r9"})
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_STATE
    assert response.command == "annotations"

    unknown = runtime.dispatch({"command": "no_such_command", "request_id": "r10"})
    assert unknown.ok is False
    assert unknown.error_code is RuntimeErrorCode.INVALID_COMMAND
    # Not a CommandName, so it is reported verbatim rather than invented.
    assert unknown.command == "no_such_command"


def test_state_events_carry_a_canonical_session_start_wall_clock(tmp_path) -> None:
    """The recorder owns the session's wall clock, and a pause does not move it.

    ``elapsed`` deliberately excludes paused time, so a client that derives the
    anchor as ``now - elapsed`` slides it forward by the whole pause duration
    on resume -- and every transcript line recorded before the pause is then
    relabelled with a later clock time.  Transporting the real start instead
    makes the anchor a fact rather than a reconstruction.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)

    before = time.time()
    assert runtime.dispatch(command("start", surface="native")).ok
    after = time.time()

    def _started_at(name: str) -> float:
        for event in reversed(events):
            if event.name is EventName.STATE and event.state.value == name:
                return float(event.payload["started_at"])
        raise AssertionError(f"no {name} state event")

    recording = _started_at("recording")
    assert before <= recording <= after

    assert runtime.dispatch(command("pause")).ok
    assert _started_at("paused") == recording
    assert runtime.dispatch(command("resume")).ok
    assert _started_at("recording") == recording

    # A reconnecting client asks for status and gets the same anchor.
    assert runtime.dispatch(command("status")).payload["started_at"] == recording

    assert runtime.dispatch(command("stop")).ok
    # Nothing is recording, so there is no anchor to report.
    assert runtime.dispatch(command("status")).payload["started_at"] == 0.0


def test_status_reports_real_capture_telemetry_or_omits_it(tmp_path) -> None:
    """Status carries measured buffer/processing counters, never invented ones.

    The batch's real loss ledger (``snapshot.loss``) reaches status; an owner
    whose batch keeps no ledger omits the keys entirely, which is what lets a
    client say "unavailable" instead of rendering a zero it has no reason to
    believe.
    """
    telemetry = _telemetry_with(tmp_path / "lossy", _LossyBatch())
    assert telemetry["segment"] == 1
    assert telemetry["elapsed"] >= 0
    assert telemetry["timeout_drops"] == 2
    assert telemetry["dropped_audio_seconds"] == 3.5
    assert telemetry["busy_skips"] == 0

    # A batch without a ledger claims no loss counters, but keeps the rest.
    telemetry = _telemetry_with(tmp_path / "ledgerless", _LedgerlessBatch())
    assert telemetry["segment"] == 1
    assert "dropped_audio_seconds" not in telemetry

    # An owner with no telemetry at all reports none, rather than zeroes.
    assert (
        "telemetry"
        not in RuntimeCoordinator(capture=FakeCapture())
        .dispatch(command("status"))
        .payload
    )


def test_a_timed_out_speaker_recall_is_reported_not_reported_as_empty(
    tmp_path, monkeypatch
) -> None:
    """An unfinished library scan is distinguishable from a clean miss.

    Both answers carry no hint, but only one of them is worth retrying, and a
    client that cannot tell them apart shows "no prior speakers" for what was
    really a timeout.
    """
    from scarecrow import speaker_recall

    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok

    def _timeout(_base, _current):
        raise speaker_recall.RecallScanTimeoutError(scanned=2, candidates=90)

    monkeypatch.setattr(speaker_recall, "recall_speaker_hint", _timeout)
    timed_out = runtime.dispatch(command("speaker_recall"))
    assert timed_out.ok is True
    assert timed_out.payload == {
        "hint": None,
        "prior_session": None,
        "timed_out": True,
    }

    def _miss(_base, _current):
        return None

    monkeypatch.setattr(speaker_recall, "recall_speaker_hint", _miss)
    missed = runtime.dispatch(command("speaker_recall"))
    assert missed.payload == {"hint": None, "prior_session": None}
