"""Unit tests for env-var-aware Config fields."""

from pathlib import Path

import pytest

import scarecrow.config as scarecrow_config
from scarecrow.config import Config

# ---------------------------------------------------------------------------
# Task 6.2 — runtime overrides for user-facing settings
# ---------------------------------------------------------------------------

_OVERRIDE_ENV_VARS = (
    "SCARECROW_DEFAULT_RECORDINGS_DIR",
    "SCARECROW_OBSIDIAN_VAULT_DIR",
    "SCARECROW_SUMMARIZER_BACKEND",
    "SCARECROW_SUMMARIZER_SERVICE_ENDPOINT",
    "SCARECROW_SUMMARIZER_SERVICE_MODEL",
    "SCARECROW_PDF_REPORT_ENABLED",
    "SCARECROW_SEGMENT_DURATION_SECONDS",
    "SCARECROW_SUMMARIZER_GGUF_REPO_ID",
    "SCARECROW_SUMMARIZER_GGUF_FILENAME",
    "SCARECROW_PDF_RENDER_TIMEOUT_SECONDS",
    "SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR",
    "SCARECROW_LIVE_SUMMARY",
    "SCARECROW_LIVE_SUMMARY_GGUF",
    "SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS",
    "SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS",
    "LOCAL_MODELS_DIR",
)


@pytest.fixture(autouse=True)
def _clean_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure no override env var leaks between tests."""
    for name in _OVERRIDE_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_recordings_dir_default_is_home_recordings() -> None:
    """No env var -> DEFAULT_RECORDINGS_DIR falls back to ~/recordings."""
    assert Path.home() / "recordings" == Config().DEFAULT_RECORDINGS_DIR


def test_recordings_dir_env_var_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SCARECROW_DEFAULT_RECORDINGS_DIR overrides the recordings dir with no rebuild."""
    monkeypatch.setenv("SCARECROW_DEFAULT_RECORDINGS_DIR", str(tmp_path))
    assert tmp_path == Config().DEFAULT_RECORDINGS_DIR


def test_obsidian_vault_dir_default_is_icloud_path() -> None:
    """No env var -> OBSIDIAN_VAULT_DIR falls back to the hardcoded iCloud vault."""
    cfg = Config()
    assert cfg.OBSIDIAN_VAULT_DIR is not None
    assert cfg.OBSIDIAN_VAULT_DIR.name == "Transcriptions Summaries"


def test_obsidian_vault_dir_env_var_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SCARECROW_OBSIDIAN_VAULT_DIR overrides the vault path with no rebuild."""
    monkeypatch.setenv("SCARECROW_OBSIDIAN_VAULT_DIR", str(tmp_path))
    assert tmp_path == Config().OBSIDIAN_VAULT_DIR


def test_obsidian_vault_dir_empty_string_disables_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty SCARECROW_OBSIDIAN_VAULT_DIR disables sync (OBSIDIAN_VAULT_DIR=None).

    ``None`` is what ``summarizer._sync_to_obsidian`` checks to skip syncing
    entirely (see summarizer.py: ``if vault is None or not vault.is_dir()``).
    """
    monkeypatch.setenv("SCARECROW_OBSIDIAN_VAULT_DIR", "")
    assert Config().OBSIDIAN_VAULT_DIR is None


def test_obsidian_vault_dir_none_literal_disables_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The literal "none" (case-insensitive) also disables Obsidian sync."""
    monkeypatch.setenv("SCARECROW_OBSIDIAN_VAULT_DIR", "None")
    assert Config().OBSIDIAN_VAULT_DIR is None


def test_summarizer_backend_default_is_gguf() -> None:
    assert Config().SUMMARIZER_BACKEND == "gguf"


def test_removed_mlx_backend_setting_reads_as_gguf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leftover SCARECROW_SUMMARIZER_BACKEND=mlx still starts, as gguf."""
    monkeypatch.setenv("SCARECROW_SUMMARIZER_BACKEND", " MLX ")
    assert Config().SUMMARIZER_BACKEND == "gguf"


def test_summarizer_backend_invalid_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_SUMMARIZER_BACKEND", "bogus")
    with pytest.raises(ValueError, match="SCARECROW_SUMMARIZER_BACKEND must be 'gguf'"):
        Config()


def test_pdf_report_enabled_default_is_true() -> None:
    assert Config().PDF_REPORT_ENABLED is True


def test_pdf_report_enabled_env_var_override_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCARECROW_PDF_REPORT_ENABLED coerces to bool with no rebuild."""
    monkeypatch.setenv("SCARECROW_PDF_REPORT_ENABLED", "false")
    assert Config().PDF_REPORT_ENABLED is False


def test_pdf_report_enabled_env_var_override_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_PDF_REPORT_ENABLED", "1")
    assert Config().PDF_REPORT_ENABLED is True


def test_pdf_report_enabled_invalid_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_PDF_REPORT_ENABLED", "maybe")
    with pytest.raises(
        ValueError, match="SCARECROW_PDF_REPORT_ENABLED must be a boolean"
    ):
        Config()


def test_segment_duration_seconds_default_is_3600() -> None:
    assert Config().SEGMENT_DURATION_SECONDS == 3600


def test_segment_duration_seconds_env_var_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCARECROW_SEGMENT_DURATION_SECONDS overrides the segment length, no rebuild."""
    monkeypatch.setenv("SCARECROW_SEGMENT_DURATION_SECONDS", "1800")
    assert Config().SEGMENT_DURATION_SECONDS == 1800


def test_segment_duration_seconds_non_integer_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_SEGMENT_DURATION_SECONDS", "abc")
    with pytest.raises(
        ValueError, match="SCARECROW_SEGMENT_DURATION_SECONDS must be an integer"
    ):
        Config()


def test_segment_duration_seconds_non_positive_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_SEGMENT_DURATION_SECONDS", "0")
    with pytest.raises(
        ValueError,
        match="SCARECROW_SEGMENT_DURATION_SECONDS must be a positive integer",
    ):
        Config()


def test_pdf_render_timeout_seconds_default_is_60() -> None:
    assert Config().PDF_RENDER_TIMEOUT_SECONDS == 60.0


def test_pdf_render_timeout_seconds_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCARECROW_PDF_RENDER_TIMEOUT_SECONDS overrides the render timeout, no rebuild."""
    monkeypatch.setenv("SCARECROW_PDF_RENDER_TIMEOUT_SECONDS", "30")
    assert Config().PDF_RENDER_TIMEOUT_SECONDS == 30.0


def test_pdf_render_timeout_seconds_non_numeric_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_PDF_RENDER_TIMEOUT_SECONDS", "abc")
    with pytest.raises(
        ValueError, match="SCARECROW_PDF_RENDER_TIMEOUT_SECONDS must be a number"
    ):
        Config()


def test_pdf_render_timeout_seconds_zero_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_PDF_RENDER_TIMEOUT_SECONDS", "0")
    with pytest.raises(
        ValueError,
        match="SCARECROW_PDF_RENDER_TIMEOUT_SECONDS must be a positive, finite number",
    ):
        Config()


def test_pdf_render_timeout_seconds_negative_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_PDF_RENDER_TIMEOUT_SECONDS", "-5")
    with pytest.raises(
        ValueError,
        match="SCARECROW_PDF_RENDER_TIMEOUT_SECONDS must be a positive, finite number",
    ):
        Config()


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_pdf_render_timeout_seconds_non_finite_raises_value_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """nan/inf/-inf all parse as float() but must be rejected: subprocess.run's
    timeout never fires for a non-finite value, defeating the PDF render
    timeout safety net."""
    monkeypatch.setenv("SCARECROW_PDF_RENDER_TIMEOUT_SECONDS", value)
    with pytest.raises(
        ValueError,
        match="SCARECROW_PDF_RENDER_TIMEOUT_SECONDS must be a positive, finite number",
    ):
        Config()


def test_vad_mic_abs_energy_floor_default_is_activated_value() -> None:
    """Shipped default (Cluster 2 A2.6 activation, 2026-08-01): 0.002 is an
    active gate, not an inert default. Validated via A1.4/A1.5 measurement
    + owner manual test. ``0.0`` disables the gate as an explicit override.
    """
    assert Config().VAD_MIC_ABS_ENERGY_FLOOR == 0.002
    assert Config().VAD_MIC_ABS_ENERGY_FLOOR != 0.0
    assert Config(VAD_MIC_ABS_ENERGY_FLOOR=0.0).VAD_MIC_ABS_ENERGY_FLOOR == 0.0


def test_vad_mic_abs_energy_floor_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR overrides the floor, no rebuild."""
    monkeypatch.setenv("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", "0.0025")
    assert Config().VAD_MIC_ABS_ENERGY_FLOOR == 0.0025


def test_vad_mic_abs_energy_floor_non_numeric_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", "abc")
    with pytest.raises(
        ValueError, match="SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR must be a number"
    ):
        Config()


def test_vad_mic_abs_energy_floor_negative_raises_value_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", "-0.001")
    with pytest.raises(
        ValueError,
        match="SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR must be a non-negative, finite "
        "number",
    ):
        Config()


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_vad_mic_abs_energy_floor_non_finite_raises_value_error(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", value)
    with pytest.raises(
        ValueError,
        match="SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR must be a non-negative, finite "
        "number",
    ):
        Config()


def test_model_ids_env_var_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Summarizer model-ID settings override independently with no rebuild."""
    monkeypatch.setenv("SCARECROW_SUMMARIZER_GGUF_REPO_ID", "acme/custom-gguf")
    monkeypatch.setenv("SCARECROW_SUMMARIZER_GGUF_FILENAME", "custom.gguf")

    cfg = Config()

    assert cfg.SUMMARIZER_GGUF_REPO_ID == "acme/custom-gguf"
    assert cfg.SUMMARIZER_GGUF_FILENAME == "custom.gguf"


# ---------------------------------------------------------------------------
# Task 6.3 — module-level __getattr__ de-duplication
# ---------------------------------------------------------------------------


def test_module_getattr_resolves_field_not_in_module_dict() -> None:
    """A Config field is reachable as a module attr without a mirror global.

    The mirror-assignment block was deleted in favor of PEP 562
    ``__getattr__``; confirm the name resolves via the fallback hook and not
    a hard-coded module global.
    """
    # A prior test in the same pytest process may have overridden a config
    # field by assigning to the config module attribute and restoring it (via
    # a finally block or pytest's monkeypatch.setattr). Because __getattr__
    # makes the "original" read succeed, that restore RE-ASSIGNS the attribute
    # rather than deleting it, leaving a real module global behind. (mock.patch
    # is the exception — it delattr()s on teardown for a __getattr__-resolved
    # name.) Clear any such leak so we exercise the __getattr__ path — then
    # prove access still resolves after the global is gone.
    vars(scarecrow_config).pop("SAMPLE_RATE", None)
    assert "SAMPLE_RATE" not in vars(scarecrow_config)
    assert scarecrow_config.SAMPLE_RATE == scarecrow_config.config.SAMPLE_RATE


def test_module_getattr_matches_singleton_for_all_new_settings() -> None:
    """__getattr__ resolves each newly-overridable setting."""
    names = (
        "DEFAULT_RECORDINGS_DIR",
        "OBSIDIAN_VAULT_DIR",
        "SUMMARIZER_BACKEND",
        "PDF_REPORT_ENABLED",
        "SEGMENT_DURATION_SECONDS",
        "SUMMARIZER_GGUF_REPO_ID",
        "SUMMARIZER_GGUF_FILENAME",
    )
    for name in names:
        # See test_module_getattr_resolves_field_not_in_module_dict: other
        # suites temporarily override a config field by assigning to the config
        # module attribute and restoring it in a finally / teardown (e.g.
        # test_speaker_bootstrap does ``cfg.DEFAULT_RECORDINGS_DIR = tmp_path``
        # then restores the original). Because __getattr__ makes the "original"
        # read succeed, the restore is a re-ASSIGNMENT that recreates a real
        # module global. When such a suite shares a pytest process with this
        # one, the leaked global would fail the ``not in vars`` check below.
        # Clear any leak first so we exercise the __getattr__ hook, not it.
        vars(scarecrow_config).pop(name, None)
        assert name not in vars(scarecrow_config), (
            f"{name} should not be a mirror global"
        )
        assert getattr(scarecrow_config, name) == getattr(scarecrow_config.config, name)


def test_from_import_of_mirrored_name_still_works() -> None:
    """`from scarecrow.config import NAME` (as used by __main__.py) still works.

    __main__.py does ``from scarecrow.config import OBSIDIAN_VAULT_DIR`` at
    module scope; exercise the same import form here to prove PEP 562
    ``__getattr__`` satisfies it now that the mirror assignment is gone.
    """
    from scarecrow.config import OBSIDIAN_VAULT_DIR

    assert OBSIDIAN_VAULT_DIR == scarecrow_config.config.OBSIDIAN_VAULT_DIR


def test_module_getattr_raises_attribute_error_for_unknown_name() -> None:
    with pytest.raises(AttributeError, match="has no attribute 'NOT_A_REAL_SETTING'"):
        scarecrow_config.NOT_A_REAL_SETTING  # noqa: B018


# ---------------------------------------------------------------------------
# Residual-echo discount knobs (TASKS.md row 0t)
# ---------------------------------------------------------------------------


def test_aec_residual_defaults() -> None:
    """Owner-calibrated default: leak 0.25 over a 200 ms tail."""
    cfg = Config()
    assert cfg.AEC_RESIDUAL_LEAK_RATIO == 0.25
    assert cfg.AEC_RESIDUAL_TAIL_MS == 200
    assert Config(AEC_RESIDUAL_LEAK_RATIO=0.0).AEC_RESIDUAL_LEAK_RATIO == 0.0


def test_aec_residual_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_AEC_RESIDUAL_LEAK_RATIO", "0.35")
    monkeypatch.setenv("SCARECROW_AEC_RESIDUAL_TAIL_MS", "300")
    cfg = Config()
    assert cfg.AEC_RESIDUAL_LEAK_RATIO == 0.35
    assert cfg.AEC_RESIDUAL_TAIL_MS == 300


@pytest.mark.parametrize("value", ["abc", "-0.1", "inf", "nan"])
def test_aec_residual_leak_ratio_rejects_bad_values(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_RESIDUAL_LEAK_RATIO", value)
    with pytest.raises(ValueError, match="SCARECROW_AEC_RESIDUAL_LEAK_RATIO must be"):
        Config()


@pytest.mark.parametrize("value", ["abc", "0", "9", "-200"])
def test_aec_residual_tail_ms_rejects_bad_values(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SCARECROW_AEC_RESIDUAL_TAIL_MS", value)
    with pytest.raises(ValueError, match="SCARECROW_AEC_RESIDUAL_TAIL_MS must be"):
        Config()


# ---------------------------------------------------------------------------
# Task 1.1 — live summary flags
# ---------------------------------------------------------------------------


def test_live_summary_default_enabled() -> None:
    """No env var -> the running live summary is on."""
    assert Config().LIVE_SUMMARY is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_live_summary_env_var_disables(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """SCARECROW_LIVE_SUMMARY="0" (and friends) disables the running summary."""
    monkeypatch.setenv("SCARECROW_LIVE_SUMMARY", value)
    assert Config().LIVE_SUMMARY is False


def test_live_summary_env_var_enables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCARECROW_LIVE_SUMMARY", "1")
    assert Config().LIVE_SUMMARY is True


def test_live_summary_gguf_default_is_benchmarked_12b(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Default live GGUF is the 12B selected by benchmarks/live_summary_cadence.py."""
    monkeypatch.setenv("LOCAL_MODELS_DIR", str(tmp_path))
    cfg = Config()
    assert (
        tmp_path
        / "gemma-4-repaired"
        / "gemma-4-12b-it-qat-q4_0-2026-07-15-repaired.gguf"
    ) == cfg.LIVE_SUMMARY_GGUF


def test_live_summary_gguf_env_var_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    override = tmp_path / "custom.gguf"
    monkeypatch.setenv("SCARECROW_LIVE_SUMMARY_GGUF", str(override))
    assert override == Config().LIVE_SUMMARY_GGUF


def test_live_summary_gguf_env_var_expands_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCARECROW_LIVE_SUMMARY_GGUF", "~/custom-live.gguf")
    assert Path.home() / "custom-live.gguf" == Config().LIVE_SUMMARY_GGUF


def test_service_settings_default_off_and_loopback_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Optional loopback service settings never alter the embedded default."""
    cfg = Config()
    assert cfg.SUMMARIZER_BACKEND == "gguf"
    assert cfg.SUMMARIZER_SERVICE_ENDPOINT is None
    assert cfg.SUMMARIZER_SERVICE_MODEL == ""
    monkeypatch.setenv("SCARECROW_SUMMARIZER_SERVICE_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("SCARECROW_SUMMARIZER_SERVICE_MODEL", " m ")
    cfg = Config()
    assert cfg.SUMMARIZER_SERVICE_ENDPOINT == "http://127.0.0.1:1"
    assert cfg.SUMMARIZER_SERVICE_MODEL == "m"
    for bad in ("http://localhost:1", "http://u:p@127.0.0.1:1", "https://[::1]:1"):
        monkeypatch.setenv("SCARECROW_SUMMARIZER_SERVICE_ENDPOINT", bad)
        with pytest.raises(ValueError, match="SERVICE_ENDPOINT"):
            Config()


def test_prior_context_character_budget_defaults_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Config()
    assert cfg.PRIOR_CONTEXT_POSTSTOP_MAX_CHARS == 8000
    assert cfg.PRIOR_CONTEXT_LIVE_MAX_CHARS == 2400

    monkeypatch.setenv("SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS", "6400")
    monkeypatch.setenv("SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS", "1800")
    cfg = Config()
    assert cfg.PRIOR_CONTEXT_POSTSTOP_MAX_CHARS == 6400
    assert cfg.PRIOR_CONTEXT_LIVE_MAX_CHARS == 1800


@pytest.mark.parametrize(
    ("name", "value", "ceiling"),
    [
        ("SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS", "8001", "8000"),
        ("SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS", "nope", "integer"),
        ("SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS", "12289", "12288"),
        ("SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS", "-1", "between 0"),
    ],
)
def test_prior_context_character_budgets_reject_out_of_range_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, ceiling: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=ceiling):
        Config()
