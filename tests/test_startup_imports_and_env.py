"""
Import smoke tests for scarecrow's top-level modules, plus runtime environment setup (HF
hub offline vars, macOS WeasyPrint library fallback, resummarize's runtime-before-import
ordering).
"""

from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# 1. Package importability
# ---------------------------------------------------------------------------


def test_scarecrow_package_is_importable() -> None:
    """The top-level `scarecrow` package must be importable."""
    import scarecrow  # noqa: F401


def test_scarecrow_config_is_importable() -> None:
    """scarecrow.config must be importable (required by almost every module)."""
    import scarecrow.config  # noqa: F401


def test_scarecrow_transcriber_is_importable() -> None:
    """scarecrow.transcriber must be importable without loading any models."""
    import scarecrow.transcriber  # noqa: F401


def test_scarecrow_app_is_importable() -> None:
    """Retired app import smoke now checks the actual native control plane."""
    import scarecrow.capture_executor
    import scarecrow.native_bridge  # noqa: F401


def test_scarecrow_recorder_does_not_import_sounddevice() -> None:
    """Importing scarecrow.recorder must not trigger sounddevice import.

    sounddevice initializes PortAudio at import time, spawning CoreAudio
    background threads that crash the interpreter during test-suite teardown.
    recorder.py must use lazy imports — sounddevice only loads inside
    AudioRecorder.start(), never at module level.
    """
    import scarecrow.recorder

    assert not hasattr(scarecrow.recorder, "sd"), (
        "scarecrow.recorder must not bind 'sd' at module level"
    )


# ---------------------------------------------------------------------------
# 2. Console-script entry point
# ---------------------------------------------------------------------------


def test_main_function_is_importable() -> None:
    """scarecrow.__main__.main must exist and be callable.

    This is the function wired to the `scarecrow` console script in
    pyproject.toml.  If it can't be imported, the script entry point crashes
    before printing a single line.
    """
    from scarecrow.__main__ import main

    assert callable(main)


# ---------------------------------------------------------------------------
# 3. HF Hub offline flags set at module level
# ---------------------------------------------------------------------------


def test_hf_hub_offline_set_by_main_module() -> None:
    """HF_HUB_OFFLINE must be set to '1' by __main__ module-level code.

    Without this, HuggingFace Hub tries to fetch model metadata from the
    network on every startup, adding 30-60s of delay even when models are
    cached locally.
    """
    import importlib

    importlib.import_module("scarecrow.__main__")
    assert os.environ.get("HF_HUB_OFFLINE") == "1", (
        "HF_HUB_OFFLINE must be set to '1' at __main__ module level to prevent "
        "network requests during model loading"
    )


def test_hf_hub_disable_implicit_token_set_by_main_module() -> None:
    """HF_HUB_DISABLE_IMPLICIT_TOKEN must be set by __main__ module-level code."""
    import importlib

    importlib.import_module("scarecrow.__main__")
    assert os.environ.get("HF_HUB_DISABLE_IMPLICIT_TOKEN") == "1"


def test_runtime_sets_macos_weasyprint_library_fallback(monkeypatch) -> None:
    """macOS startup must expose Homebrew GLib to WeasyPrint imports."""
    from scarecrow import runtime

    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(runtime.sys, "platform", "darwin")

    runtime.configure_runtime_environment()

    assert os.environ["DYLD_FALLBACK_LIBRARY_PATH"] == "/opt/homebrew/lib"


def test_runtime_preserves_existing_macos_library_fallback(monkeypatch) -> None:
    """An explicit loader configuration must take precedence over the default."""
    from scarecrow import runtime

    monkeypatch.setenv("DYLD_FALLBACK_LIBRARY_PATH", "/custom/lib")
    monkeypatch.setattr(runtime.sys, "platform", "darwin")

    runtime.configure_runtime_environment()

    assert os.environ["DYLD_FALLBACK_LIBRARY_PATH"] == "/custom/lib"


def test_resummarize_configures_runtime_before_summarizer_import() -> None:
    """The direct re-summarization script configures PDF runtime dependencies first."""
    source = (Path(__file__).parent.parent / "scripts" / "resummarize.py").read_text(
        encoding="utf-8"
    )

    assert source.index("configure_runtime_environment()") < source.index(
        "from scarecrow.summarizer import summarize_session"
    )


def test_runtime_does_not_set_macos_library_fallback_on_other_platforms(
    monkeypatch,
) -> None:
    """The Homebrew loader fallback must remain macOS-specific."""
    from scarecrow import runtime

    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(runtime.sys, "platform", "linux")

    runtime.configure_runtime_environment()

    assert "DYLD_FALLBACK_LIBRARY_PATH" not in os.environ
