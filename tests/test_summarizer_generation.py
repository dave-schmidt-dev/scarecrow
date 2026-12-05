"""Legacy adapters require immutable admission; generation doubles only."""

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.components.assets import inspect_asset
from scarecrow.live_speaker_labels import append_op
from scarecrow.summarizer import (
    _generate,
    summarize_session,
    summarize_session_segments,
)
from scarecrow.summarizer.backends import GenerationSettings, bind_summary_job
from scarecrow.summarizer.generation import admit_generation, overlay_live_speakers
from tests.test_component_assets import gguf_bytes
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def test_generate_loads_model_and_returns_text(tmp_path: Path) -> None:
    gguf = tmp_path / "model.gguf"
    gguf.touch()

    mock_llm = MagicMock()
    mock_llm.create_chat_completion.return_value = {
        "choices": [{"message": {"content": "## Summary\nGenerated summary"}}],
        "usage": {"total_tokens": 300},
    }

    with patch("llama_cpp.Llama", return_value=mock_llm) as mock_cls:
        text, tokens = _generate(gguf, "system prompt", "user content", 8192)

    assert text == "## Summary\nGenerated summary"
    assert tokens == 300
    mock_cls.assert_called_once_with(
        model_path=str(gguf),
        n_ctx=8192,
        n_gpu_layers=-1,
        flash_attn=True,
        verbose=False,
    )
    mock_llm.create_chat_completion.assert_called_once()
    call_kw = mock_llm.create_chat_completion.call_args[1]
    messages = call_kw["messages"]
    assert any(m["role"] == "system" for m in messages)
    assert any(m["role"] == "user" for m in messages)


def test_qwen4_uses_card_sampling_while_legacy_models_keep_prior_defaults(tmp_path):
    qwen_path = tmp_path / "qwen4.gguf"
    qwen_path.write_bytes(gguf_bytes(architecture="qwen4"))
    gemma_path = tmp_path / "custom.gguf"
    gemma_path.write_bytes(gguf_bytes(architecture="gemma4"))

    qwen = GenerationSettings.for_asset(inspect_asset(qwen_path), 4096)
    legacy = GenerationSettings.for_asset(inspect_asset(gemma_path), 4096)
    assert (qwen.temperature, qwen.top_p, qwen.top_k, qwen.min_p) == (
        0.7,
        0.80,
        20,
        0.0,
    )
    assert (qwen.presence_penalty, qwen.repeat_penalty) == (1.5, 1.0)
    assert (legacy.temperature, legacy.top_p, legacy.top_k, legacy.repeat_penalty) == (
        0.3,
        0.95,
        40,
        1.1,
    )


def test_generate_cleans_up_on_error(tmp_path: Path) -> None:
    gguf = tmp_path / "model.gguf"
    gguf.touch()

    mock_llm = MagicMock()
    mock_llm.create_chat_completion.side_effect = RuntimeError("OOM")

    with (
        patch("llama_cpp.Llama", return_value=mock_llm),
        pytest.raises(RuntimeError, match="OOM"),
    ):
        _generate(gguf, "system", "user", 8192)


def test_generate_debug_log_scrubs_raw_text(tmp_path: Path, caplog) -> None:
    """_generate must never write raw model output text to the log.

    Only a length + short hash may reach debug.log — the previous behavior
    logged the first 500 chars of model output verbatim, which leaked
    transcript/summary content into a file that persists on disk.
    """
    gguf = tmp_path / "model.gguf"
    gguf.touch()
    secret_phrase = "the confidential acquisition target is codenamed falcon"

    mock_llm = MagicMock()
    mock_llm.create_chat_completion.return_value = {
        "choices": [{"message": {"content": f"## Summary\n{secret_phrase}"}}],
        "usage": {"total_tokens": 42},
    }

    with (
        caplog.at_level(logging.DEBUG, logger="scarecrow.summarizer"),
        patch("llama_cpp.Llama", return_value=mock_llm),
    ):
        _generate(gguf, "system", "user", 8192)

    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert secret_phrase not in log_text
    assert "len=" in log_text
    assert "sha256=" in log_text


@pytest.mark.parametrize(
    "filename", ["summary.md", "summary_benchmark.md", "summary_seg1.md"]
)
def test_unqualified_facade_and_error_never_touch_originals(
    tmp_path, monkeypatch, filename
):
    path = tmp_path / filename
    path.write_bytes(b"protected")

    def forbidden(*_a, **kw):
        raise AssertionError("backend must not be discovered")

    monkeypatch.setattr("scarecrow.summarizer._create_backend", forbidden)
    progress = []
    assert (
        summarize_session(
            tmp_path, output_name=filename, progress_callback=progress.append
        )
        is None
    )
    assert path.read_bytes() == b"protected"
    assert progress


def test_facade_consumes_existing_bound_job_and_owner(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="facade", context_budget=4096
    )
    owner = ExistingOwner(FakeCompletion())
    originals = {p: p.read_bytes() for p in session.iterdir() if p.is_file()}
    with bind_summary_job(job, owner=owner):
        result = summarize_session(
            session, store=store, admission=admission, pdf_adapter=fake_pdf
        )
    assert result == session / "summary_versions/facade/summary.md"
    assert len(owner.jobs) == len(owner.llm.calls) == 1
    assert all(p.read_bytes() == raw for p, raw in originals.items())


def test_facade_backend_failure_returns_no_error_summary(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="failed", context_budget=4096
    )
    original = (session / "summary.md").read_bytes()
    result = summarize_session(
        session,
        store=store,
        admission=admission,
        owner=ExistingOwner(FakeCompletion(outputs=[RuntimeError("private")])),
    )
    assert result is None
    assert (session / "summary.md").read_bytes() == original
    assert not (session / "summary_versions/failed").exists()


def test_bound_qualified_intent_cannot_discover_legacy_without_admission(
    tmp_path, monkeypatch
):
    _store, session, job = synthetic(tmp_path)
    before = {p.name: p.read_bytes() for p in session.iterdir() if p.is_file()}
    monkeypatch.setattr(
        "scarecrow.summarizer._create_backend",
        lambda *_a, **kw: pytest.fail(
            "bound qualified intent discovered configured backend"
        ),
    )
    with bind_summary_job(job, owner=None):
        assert summarize_session(session) is None
        assert summarize_session_segments(session, 2) is None
    assert all((session / name).read_bytes() == data for name, data in before.items())


def test_roster_placeholders_use_automatic_overlay_rule(tmp_path):
    session = tmp_path / "session"
    session.mkdir()
    journal_entries = [(f"e{index}", "sys") for index in range(3)]
    append_op(
        session,
        {
            "op": "roster",
            "members": [
                {"id": "ls:1", "name": "Avery", "home": "sys"},
                {"id": "ls:2", "name": "Blake", "home": "sys"},
            ],
        },
        entries=journal_entries,
    )
    for entry_id, speaker_id, cluster in (
        ("e0", "ls:voice:sys:3", "c:sys:3"),
        ("e1", "ls:voice:sys:3", "c:sys:3"),
        ("e2", "ls:1", "c:sys:1"),
    ):
        append_op(
            session,
            {
                "op": "detect",
                "entry_id": entry_id,
                "speaker_id": speaker_id,
                "cluster": cluster,
                "confidence": 1.0,
            },
            entries=journal_entries,
        )
    projection = {
        "entries": [
            {
                "entry_id": f"e{index}",
                "source": "sys",
                "entry_type": "transcript",
                "source_digest": f"d{index}",
            }
            for index in range(3)
        ]
    }
    events = [
        {"type": "transcript", "_source_entry_digest": "d0"},
        {"type": "transcript", "speaker": "Diarized", "_source_entry_digest": "d1"},
        {
            "type": "transcript",
            "speaker": "Diarized",
            "speaker_auto": True,
            "_source_entry_digest": "d2",
        },
    ]
    result = overlay_live_speakers(events, projection, session)
    lines = {
        event.get("_source_entry_digest"): event
        for event in result
        if event.get("type") == "transcript"
    }
    assert lines["d0"]["speaker"] == "Speaker 1" and lines["d0"]["speaker_auto"] is True
    assert lines["d1"]["speaker"] == "Diarized" and "speaker_auto" not in lines["d1"]
    assert lines["d2"]["speaker"] == "Avery" and lines["d2"]["speaker_auto"] is True
    assert lines["d2"]["_human_voice_override"] is False
