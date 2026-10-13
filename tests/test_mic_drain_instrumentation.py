"""Content-free mic drain and STT result instrumentation, and debug log rotation.

Synthetic audio, energies and transcripts only. The ``mic_vad_drain`` and
``mic_stt_result`` lines join on ``window_elapsed``; neither carries text.
"""

from __future__ import annotations

import logging
import logging.handlers
import re
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow.batching import BatchCoordinator
from scarecrow.native_bridge import logging_setup
from scarecrow.transcriber import Transcriber
from tests.test_batching import FakeRecorder, _bindings, _wait_pending

AUDIO = np.full(8000, 0.1, dtype=np.float32)
PRIMARY = [0.05] * 10
BURST = [0.05] + [0.0] * 9  # 10% speech frames, mean above the absolute floor
LOW_FLOOR = [0.001] * 10  # clears only the low-floor streak gate
FIELD = re.compile(r"(\w+)=(\S+)")
SUBMIT_GATES = {
    "submitted_primary",
    "submitted_burst_rescue",
    "submitted_streak_confirmed",
}


def _lines(caplog, prefix: str) -> list[dict[str, str]]:
    return [
        dict(FIELD.findall(record.getMessage()))
        for record in caplog.records
        if record.getMessage().startswith(prefix)
    ]


def test_each_submit_path_emits_one_labeled_drain_line(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.batch_policy")
    bindings, _, _, _, _, submissions = _bindings()
    coordinator = BatchCoordinator(bindings)
    streak = bindings.cfg.VAD_LOW_FLOOR_STREAK
    mic = FakeRecorder()
    drains = [(5, PRIMARY), (9, BURST)]
    drains += [(12 + index, LOW_FLOOR) for index in range(streak)]
    for elapsed, energies in drains:
        mic.drain_to_silence_result = (AUDIO, energies)
        coordinator.poll_drain(mic, None, elapsed)
        _wait_pending(coordinator)  # the mic slot is free for the next drain
    coordinator.shutdown(wait=True)

    lines = _lines(caplog, "mic_vad_drain ")
    assert len(lines) == len(drains)
    submits = [line for line in lines if line["gate"] in SUBMIT_GATES]
    assert [line["gate"] for line in submits] == [
        "submitted_primary",
        "submitted_burst_rescue",
        "submitted_streak_confirmed",
    ]
    assert [line["gate"] for line in lines].count("pending_low_floor_streak") == (
        streak - 1
    )
    # window_elapsed is a float equal to the window start each job carried.
    assert [elapsed for _, _, elapsed in submissions] == [0, 5, 9]
    for line, (_, _, elapsed) in zip(submits, submissions, strict=True):
        assert re.fullmatch(r"\d+\.\d{3}", line["window_elapsed"])
        assert float(line["window_elapsed"]) == elapsed


def _transcribe(text: str, tokens: list[dict] | None, *, source: str = "mic"):
    transcriber = Transcriber()
    transcriber._ready = True
    transcriber._model_manager = MagicMock()
    response = {"text": text}
    if tokens is not None:
        response["tokens"] = tokens
    with patch("scarecrow.transcriber.client.stt_pcm", return_value=response):
        transcriber.transcribe_batch(
            np.zeros(32000, dtype=np.float32), 12, source=source, with_tokens=True
        )


def test_mic_stt_result_line_is_numeric_and_carries_no_text(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.transcriber")
    tokens = [
        {"start": 0.25, "end": 0.5, "text": " Zebra"},
        {"start": 0.5, "end": 0.9, "text": " quokka"},
        {"start": 0.9, "end": 0.95, "text": "."},
    ]
    _transcribe("Zebra quokka.", tokens)
    _transcribe("Zebra quokka.", tokens, source="sys")  # sys results are not logged

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("mic_stt_result ")
    ]
    assert len(messages) == 1
    assert not re.search(r"zebra|quokka", messages[0], re.IGNORECASE)
    fields = dict(FIELD.findall(messages[0]))
    numeric = {
        "window_elapsed": 12.0,
        "audio_s": 2.0,
        "tokens": 2,
        "first_token_start": 0.25,
        "first_token_s": 0.25,
        "chars": len("Zebra quokka."),
    }
    for name, expected in numeric.items():
        assert float(fields[name]) == pytest.approx(expected), name
    assert fields["outcome"] == "kept"


def test_filtered_mic_results_are_still_counted_without_text(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.transcriber")
    repeated = [
        {"start": start, "end": start + 0.3, "text": " walrus"}
        for start in (0.0, 0.3, 0.6)
    ]
    _transcribe("walrus walrus walrus", repeated)  # repeated-word hallucination
    _transcribe("Walrus", [{"start": 2.0, "end": 2.1, "text": " Walrus"}])
    _transcribe("", None)

    lines = _lines(caplog, "mic_stt_result ")
    assert [line["outcome"] for line in lines] == [
        "hallucination",
        "tiny_token",
        "empty",
    ]
    assert "walrus" not in caplog.text.lower()
    assert lines[2]["first_token_start"] == "nan" and lines[2]["tokens"] == "0"


@pytest.fixture
def restore_root_logging():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.mark.parametrize(
    ("debug", "expected"),
    [(True, (8 * 1024 * 1024, 3)), (False, (1024 * 1024, 2))],
)
def test_debug_rotation_is_8_mib_x_3_and_default_is_unchanged(
    tmp_path, monkeypatch, restore_root_logging, debug, expected
):
    path = tmp_path / "bridge.log"
    monkeypatch.setattr(logging_setup, "_bridge_log_path", lambda *, worker: path)

    assert logging_setup._configure_bridge_logging(worker=True, debug=debug) == path

    handlers = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.handlers.RotatingFileHandler)
    ]
    assert len(handlers) == 1
    assert (handlers[0].maxBytes, handlers[0].backupCount) == expected
