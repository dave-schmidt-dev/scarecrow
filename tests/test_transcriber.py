"""Tests for the batch-only Transcriber."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.transcriber import Transcriber, TranscriberBindings

# ---------------------------------------------------------------------------
# Transcriber unit tests
# ---------------------------------------------------------------------------


def test_prepare_sets_is_ready() -> None:
    """prepare() should set is_ready."""
    t = Transcriber()
    assert not t.is_ready

    t.prepare()

    assert t.is_ready
    t.shutdown(timeout=0)


def test_slow_inference_logs_duration_without_result_payload(caplog) -> None:
    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()
    with (
        patch("scarecrow.transcriber.time.monotonic", side_effect=(1.0, 2.1)),
        patch(
            "scarecrow.transcriber.client.stt_pcm",
            return_value={"text": "not logged"},
        ),
        caplog.at_level("WARNING", logger="scarecrow.transcriber"),
    ):
        assert t._transcribe_parakeet(np.zeros(16000, dtype=np.float32)) == "not logged"

    assert "Slow STT inference" in caplog.text
    assert "not logged" not in caplog.text


def test_inference_at_threshold_does_not_warn(caplog) -> None:
    t = Transcriber()
    with (
        patch("scarecrow.transcriber.time.monotonic", side_effect=(1.0, 1.9)),
        patch(
            "scarecrow.transcriber.client.stt_pcm",
            return_value={"text": ""},
        ),
        caplog.at_level("WARNING", logger="scarecrow.transcriber"),
    ):
        t._transcribe_parakeet(np.zeros(16000, dtype=np.float32))

    assert "Slow STT inference" not in caplog.text


def test_shutdown_marks_not_ready() -> None:
    """shutdown() must mark the daemon-backed transcriber not ready."""
    t = Transcriber()
    t._ready = True

    t.shutdown(timeout=0)

    assert not t.is_ready


def test_batch_transcription_error_emits_callback() -> None:
    """Batch transcription failures must surface through on_error."""
    errors: list[tuple[str, str]] = []
    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()
    t.bind(
        TranscriberBindings(
            on_error=lambda source, message: errors.append((source, message))
        )
    )

    with (
        patch.object(t, "_transcribe_parakeet", side_effect=RuntimeError("boom")),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        t.transcribe_batch(np.zeros(16000, dtype=np.float32), batch_elapsed=30)

    assert errors == [
        (
            "batch",
            "Live transcription missed some audio. Recording continues; "
            "missed audio is retried after Stop.",
        )
    ]


def test_transcribe_batch_returns_text_and_emits_callback_once() -> None:
    """The normal batch path should return text and emit one callback."""
    results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: results.append((text, elapsed))
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="hello batch"):
        text = t.transcribe_batch(np.zeros(16000, dtype=np.float32), batch_elapsed=30)

    assert text == "hello batch"
    assert results == [("hello batch", 30)]


def test_transcribe_batch_can_skip_callback_for_synchronous_flush() -> None:
    """The synchronous shutdown flush must be able to bypass the async callback."""
    results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: results.append((text, elapsed))
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="final flush"):
        text = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            batch_elapsed=30,
            emit_callback=False,
        )

    assert text == "final flush"
    assert results == []


def test_transcribe_batch_concurrent_calls_dont_crash() -> None:
    """Concurrent batch calls must complete without errors."""
    results: list[str | None] = []
    release = threading.Event()

    def slow_transcribe(audio, *, with_tokens=False, **_ctx):
        release.wait(timeout=1)
        return "done"

    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", side_effect=slow_transcribe):
        threads = [
            threading.Thread(
                target=lambda: results.append(
                    t.transcribe_batch(
                        np.zeros(16000, dtype=np.float32), 30, emit_callback=False
                    )
                ),
            )
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        time.sleep(0.05)
        release.set()
        for thread in threads:
            thread.join(timeout=2)

    assert len(results) == 2
    assert all(r == "done" for r in results)


def test_transcribe_batch_retries_on_failure() -> None:
    """transcribe_batch must retry up to 3 times before giving up."""
    call_count = 0

    def failing_then_success(audio, *, with_tokens=False, **_ctx):
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise RuntimeError("temporary failure")
        return "recovered text"

    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()

    with (
        patch.object(t, "_transcribe_parakeet", side_effect=failing_then_success),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 30, emit_callback=False
        )

    assert result == "recovered text"
    assert call_count == 3
    assert t.consecutive_failures == 0


def test_transcribe_batch_exhausts_retries() -> None:
    """After all retries fail, transcribe_batch returns None and increments failures."""
    errors: list[tuple[str, str]] = []

    t = Transcriber(
        TranscriberBindings(on_error=lambda source, msg: errors.append((source, msg)))
    )
    t._ready = True
    t._model_manager = MagicMock()

    with (
        patch.object(t, "_transcribe_parakeet", side_effect=RuntimeError("permanent")),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 30, emit_callback=False
        )

    assert result is None
    assert t.consecutive_failures == 1
    assert len(errors) == 1
    assert errors[0][1] == (
        "Live transcription missed some audio. Recording continues; "
        "missed audio is retried after Stop."
    )


def test_transcribe_batch_resets_failures_on_success() -> None:
    """A successful transcription must reset the consecutive failure count."""
    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()
    t._consecutive_failures = 5

    with patch.object(t, "_transcribe_parakeet", return_value="hello"):
        t.transcribe_batch(np.zeros(16000, dtype=np.float32), 30, emit_callback=False)

    assert t.consecutive_failures == 0


def test_transcribe_batch_source_sys_dispatches_to_sys_callback() -> None:
    """source='sys' must dispatch to on_sys_batch_result, not on_batch_result."""
    mic_results: list[tuple[str, int]] = []
    sys_results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: mic_results.append((text, elapsed)),
            on_sys_batch_result=lambda text, elapsed: sys_results.append(
                (text, elapsed)
            ),
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="system audio text"):
        text = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            batch_elapsed=55,
            source="sys",
        )

    assert text == "system audio text"
    assert sys_results == [("system audio text", 55)]
    assert mic_results == []


def test_transcribe_batch_source_mic_dispatches_to_mic_callback() -> None:
    """source='mic' (default) dispatches to on_batch_result, not on_sys_batch_result."""
    mic_results: list[tuple[str, int]] = []
    sys_results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: mic_results.append((text, elapsed)),
            on_sys_batch_result=lambda text, elapsed: sys_results.append(
                (text, elapsed)
            ),
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="mic audio text"):
        text = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            batch_elapsed=60,
            source="mic",
        )

    assert text == "mic audio text"
    assert mic_results == [("mic audio text", 60)]
    assert sys_results == []


def test_transcribe_batch_source_sys_falls_back_to_mic_callback_when_unbound() -> None:
    """source='sys' with no sys callback falls back to on_batch_result (elif branch)."""
    mic_results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: mic_results.append((text, elapsed)),
            on_sys_batch_result=None,
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="sys text"):
        text = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            batch_elapsed=70,
            source="sys",
        )

    assert text == "sys text"
    # on_sys_batch_result is None → elif branch fires on_batch_result instead
    assert mic_results == [("sys text", 70)]


def test_transcribe_batch_respects_max_retries_zero() -> None:
    """When max_retries=0, transcribe_batch must attempt exactly once and not retry."""
    call_count = 0

    def always_fail(audio, *, with_tokens=False, **_ctx):
        nonlocal call_count
        call_count += 1
        raise RuntimeError("permanent failure")

    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()

    with (
        patch.object(t, "_transcribe_parakeet", side_effect=always_fail),
        patch("scarecrow.transcriber.time.sleep") as mock_sleep,
    ):
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            30,
            emit_callback=False,
            max_retries=0,
        )

    assert result is None
    assert call_count == 1, (
        f"Expected exactly 1 attempt with max_retries=0, got {call_count}"
    )
    mock_sleep.assert_not_called()


def test_is_hallucination_repeated_token_unaffected() -> None:
    """Existing repeated-token check must still catch 'the the the the'."""
    assert Transcriber._is_hallucination("the the the the") is True
    assert Transcriber._is_hallucination("this is a real sentence") is False


def test_is_hallucination_rejects_standalone_you_variants() -> None:
    """A full transcript exactly 'you' (any case/punctuation) is a hallucination."""
    for text in ("you", "You", "you.", "YOU?", "  you  ", "You!"):
        assert Transcriber._is_hallucination(text) is True, repr(text)


def test_is_hallucination_does_not_reject_excluded_meaningful_utterances() -> None:
    """okay/yeah/bye/thank you are real complete utterances, never blacklisted."""
    for text in (
        "okay",
        "Okay.",
        "yeah",
        "Yeah!",
        "bye",
        "Bye.",
        "thank you",
        "Thank you.",
    ):
        assert Transcriber._is_hallucination(text) is False, repr(text)


def test_is_hallucination_does_not_reject_you_as_substring() -> None:
    """'you' inside a longer, real sentence must NOT be treated as a hallucination.

    This is the critical discrimination test: a naive/buggy implementation using
    substring matching (e.g. ``any(word in text.lower() for word in blacklist)`` or
    ``"you" in text.lower()``) would incorrectly flag this sentence as a
    hallucination, since "you" appears as a substring of "thank you for calling".
    The correct implementation compares the ENTIRE normalized transcript against
    the blacklist, so only an exact, whole-transcript match is rejected.
    """
    for text in (
        "thank you for calling",
        "I hope you have a great day",
        "you know what I mean",
    ):
        assert Transcriber._is_hallucination(text) is False, repr(text)


def test_transcribe_batch_drops_you_hallucination_for_mic_source() -> None:
    """transcribe_batch(source='mic') must drop a standalone 'you' hallucination."""
    mic_results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: mic_results.append((text, elapsed))
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="You."):
        text = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            batch_elapsed=10,
            source="mic",
        )

    assert text == ""
    assert mic_results == []


def test_transcribe_batch_drops_you_hallucination_for_sys_source() -> None:
    """transcribe_batch(source='sys') must drop the same standalone 'you' hallucination
    identically to the mic path — both call sites share transcribe_batch() via
    functools.partial(transcriber.transcribe_batch, source=source) in batching.py."""
    sys_results: list[tuple[str, int]] = []

    t = Transcriber(
        TranscriberBindings(
            on_sys_batch_result=lambda text, elapsed: sys_results.append(
                (text, elapsed)
            )
        )
    )
    t._ready = True
    t._model_manager = MagicMock()

    with patch.object(t, "_transcribe_parakeet", return_value="You."):
        text = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32),
            batch_elapsed=10,
            source="sys",
        )

    assert text == ""
    assert sys_results == []


def test_batch_passes_audio_directly_at_16khz() -> None:
    """Batch transcription passes 16kHz audio directly to the parakeet backend."""
    # Create 1 second of 16kHz audio
    audio_16k = np.zeros(16000, dtype=np.float32)

    captured: list[np.ndarray] = []

    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()

    def fake_transcribe_parakeet(audio, *, with_tokens=False, **_ctx):
        captured.append(audio)
        return "hello world"

    t._transcribe_parakeet = fake_transcribe_parakeet  # type: ignore[method-assign]

    t.transcribe_batch(audio_16k, batch_elapsed=30)

    assert len(captured) == 1
    assert len(captured[0]) == 16000


def test_transcribe_parakeet_requests_tokens_and_returns_words() -> None:
    """with_tokens=True asks the daemon for pieces and folds them to words."""
    tokens = [
        {"start": 0.0, "end": 0.4, "text": " hel"},
        {"start": 0.4, "end": 0.7, "text": "lo"},
    ]
    calls: list[dict] = []

    def fake_stt(audio, **kwargs):
        calls.append(kwargs)
        return {"text": "hello", "tokens": tokens}

    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()

    with patch("scarecrow.transcriber.client.stt_pcm", side_effect=fake_stt):
        result = t._transcribe_parakeet(
            np.zeros(16000, dtype=np.float32), with_tokens=True
        )

    assert calls[0]["with_tokens"] is True
    assert result.text == "hello"
    assert result.words == ((0.0, 0.7, "hello"),)


def test_transcribe_batch_with_tokens_drops_words_on_hallucination() -> None:
    """Hallucination filtering removes the words along with the text."""
    tokens = [
        {"start": 0.0, "end": 0.4, "text": " the"},
        {"start": 0.4, "end": 0.7, "text": " the"},
        {"start": 0.7, "end": 1.0, "text": " the"},
    ]

    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()

    with patch(
        "scarecrow.transcriber.client.stt_pcm",
        return_value={"text": "the the the", "tokens": tokens},
    ):
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 0, with_tokens=True
        )

    assert result == ""
    assert result.words is None
    assert t.last_words is None


def _tiny_token_transcriber(text: str, tokens: list[dict]):
    t = Transcriber()
    t._ready = True
    t._model_manager = MagicMock()
    results: dict[str, list] = {"mic": [], "sys": []}
    t.bind(
        TranscriberBindings(
            on_batch_result=lambda text, _elapsed: results["mic"].append(text),
            on_sys_batch_result=lambda text, _elapsed: results["sys"].append(text),
        )
    )
    patcher = patch(
        "scarecrow.transcriber.client.stt_pcm",
        return_value={"text": text, "tokens": tokens},
    )
    return t, results, patcher


def test_mic_single_token_under_150ms_is_dropped(caplog) -> None:
    tokens = [{"start": 2.0, "end": 2.1, "text": " Okay"}]
    t, results, patcher = _tiny_token_transcriber("Okay", tokens)

    with patcher, caplog.at_level("DEBUG", logger="scarecrow.transcriber"):
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 0, source="mic", with_tokens=True
        )

    assert result == ""
    assert result.words is None
    assert results["mic"] == []
    assert "duration=0.100s" in caplog.text
    assert "Okay" not in caplog.text


def test_mic_single_token_at_or_above_150ms_passes() -> None:
    tokens = [{"start": 2.0, "end": 2.15, "text": " Okay"}]
    t, results, patcher = _tiny_token_transcriber("Okay", tokens)

    with patcher:
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 0, source="mic", with_tokens=True
        )

    assert result == "Okay"
    assert results["mic"] == ["Okay"]


def test_mic_multi_word_reply_with_short_words_passes() -> None:
    tokens = [
        {"start": 0.0, "end": 0.05, "text": " I"},
        {"start": 0.05, "end": 0.1, "text": " see"},
    ]
    t, results, patcher = _tiny_token_transcriber("I see", tokens)

    with patcher:
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 0, source="mic", with_tokens=True
        )

    assert result == "I see"
    assert results["mic"] == ["I see"]


def test_system_audio_single_short_token_is_not_gated() -> None:
    tokens = [{"start": 2.0, "end": 2.1, "text": " Okay"}]
    t, results, patcher = _tiny_token_transcriber("Okay", tokens)

    with patcher:
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 0, source="sys", with_tokens=True
        )

    assert result == "Okay"
    assert results["sys"] == ["Okay"]
