from __future__ import annotations

import inspect


def test_speech_stack_stt_imports_and_callable() -> None:
    from speech_stack.stt import load_stt_model, transcribe_pcm

    assert callable(load_stt_model)
    assert callable(transcribe_pcm)


def test_load_stt_model_signature() -> None:
    from speech_stack.stt import load_stt_model

    sig = inspect.signature(load_stt_model)
    assert "model_id" in sig.parameters


def test_transcribe_pcm_signature() -> None:
    from speech_stack.stt import transcribe_pcm

    sig = inspect.signature(transcribe_pcm)
    assert "audio" in sig.parameters
    assert "loaded_model" in sig.parameters
    assert "sample_rate" in sig.parameters
