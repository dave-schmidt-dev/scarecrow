"""Constants and default configuration."""

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_VAD_NOISE_MULTIPLIER = 2.5


def _parse_recordings_dir(value: str | None) -> Path:
    """Resolve DEFAULT_RECORDINGS_DIR from SCARECROW_DEFAULT_RECORDINGS_DIR.

    Unset or empty falls back to the original default (``~/recordings``).
    """
    if not value:
        return Path.home() / "recordings"
    return Path(value).expanduser()


def _default_obsidian_vault_dir() -> Path:
    """The original hardcoded default Obsidian vault path."""
    return (
        Path.home()
        / "Library"
        / "Mobile Documents"
        / "iCloud~md~obsidian"
        / "Documents"
        / "Transcriptions Summaries"
    )


def _parse_obsidian_vault_dir(value: str | None) -> Path | None:
    """Resolve OBSIDIAN_VAULT_DIR from SCARECROW_OBSIDIAN_VAULT_DIR.

    Unset picks the default iCloud vault path. An empty string or the
    literal ``none`` (case-insensitive) disables Obsidian sync entirely —
    consumers treat ``obsidian_dir=None`` as "sync disabled".
    """
    if value is None:
        return _default_obsidian_vault_dir()
    if value.strip().lower() in ("", "none"):
        return None
    return Path(value).expanduser()


def _parse_summarizer_backend(value: str) -> str:
    normalized = value.strip().lower()
    # The mlx-vlm backend was removed; an old "mlx" setting means the default.
    if normalized == "mlx":
        return "gguf"
    if normalized != "gguf":
        raise ValueError(f"SCARECROW_SUMMARIZER_BACKEND must be 'gguf', got {value!r}")
    return normalized


def _default_summarizer_gguf_path() -> Path:
    """The post-stop summarizer's default repaired Gemma 4 26B on disk.

    Mirrors ``summarizer._resolve_standard_gguf`` (root overridable via
    ``LOCAL_MODELS_DIR``) without requiring the file to exist yet; the live
    summary child reports a clear status when the GGUF is absent.
    """
    models_root = Path(
        os.path.expanduser(
            os.environ.get("LOCAL_MODELS_DIR") or str(Path.home() / "models")
        )
    )
    filename = os.environ.get(
        "SCARECROW_SUMMARIZER_GGUF_STD_FILENAME",
        "gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf",
    )
    return models_root / "gemma-4-repaired" / filename


# Selected by benchmarks/live_summary_cadence.py (see its results.json):
# the 26B missed the STT-lag bar, so the largest passing model is the 12B.
LIVE_SUMMARY_GGUF_FILENAME = "gemma-4-12b-it-qat-q4_0-2026-07-15-repaired.gguf"


def _parse_live_summary_gguf(value: str | None) -> Path:
    """Resolve SCARECROW_LIVE_SUMMARY_GGUF, defaulting to the benchmarked 12B GGUF."""
    if not value:
        return _default_summarizer_gguf_path().with_name(LIVE_SUMMARY_GGUF_FILENAME)
    return Path(value).expanduser()


def _parse_service_endpoint(value: str | None) -> str | None:
    """Validate an optional literal-loopback service origin (unset: adapter default)."""
    if not value:
        return None
    from scarecrow.components.endpoint_policy import ServiceError, parse_endpoint

    try:
        parse_endpoint(value, default_port=1)
    except ServiceError as exc:
        raise ValueError(
            f"SCARECROW_SUMMARIZER_SERVICE_ENDPOINT: {exc.detail}"
        ) from exc
    return value


def _parse_pdf_report_enabled(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(
        f"SCARECROW_PDF_REPORT_ENABLED must be a boolean (true/false), got {value!r}"
    )


def _parse_aec_capture_corpus(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes", "on"):
        return True
    if normalized in ("0", "false", "no", "off"):
        return False
    raise ValueError(
        f"SCARECROW_AEC_CAPTURE_CORPUS must be a boolean (true/false), got {value!r}"
    )


def _parse_segment_duration_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError as exc:
        raise ValueError(
            f"SCARECROW_SEGMENT_DURATION_SECONDS must be an integer, got {value!r}"
        ) from exc
    if seconds <= 0:
        raise ValueError(
            "SCARECROW_SEGMENT_DURATION_SECONDS must be a positive integer, got "
            f"{value!r}"
        )
    return seconds


def _parse_prior_context_chars(value: str, env_name: str, ceiling: int) -> int:
    """Parse a bounded prior-context character budget, allowing zero to disable."""
    try:
        chars = int(value)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be an integer, got {value!r}") from exc
    if not 0 <= chars <= ceiling:
        raise ValueError(f"{env_name} must be between 0 and {ceiling}, got {value!r}")
    return chars


def _parse_vad_low_floor_streak(value: str) -> int:
    try:
        streak = int(value)
    except ValueError as exc:
        raise ValueError(
            f"SCARECROW_VAD_LOW_FLOOR_STREAK must be an integer, got {value!r}"
        ) from exc
    if streak <= 0:
        raise ValueError(
            f"SCARECROW_VAD_LOW_FLOOR_STREAK must be a positive integer, got {value!r}"
        )
    return streak


def _parse_vad_mic_abs_energy_floor(value: str) -> float:
    try:
        floor = float(value)
    except ValueError as exc:
        raise ValueError(
            f"SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR must be a number, got {value!r}"
        ) from exc
    if not math.isfinite(floor) or floor < 0:
        raise ValueError(
            "SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR must be a non-negative, finite "
            f"number, got {value!r}"
        )
    return floor


def _parse_aec_residual_leak_ratio(value: str) -> float:
    try:
        ratio = float(value)
    except ValueError as exc:
        raise ValueError(
            f"SCARECROW_AEC_RESIDUAL_LEAK_RATIO must be a number, got {value!r}"
        ) from exc
    if not math.isfinite(ratio) or ratio < 0:
        raise ValueError(
            "SCARECROW_AEC_RESIDUAL_LEAK_RATIO must be a non-negative, finite "
            f"number, got {value!r}"
        )
    return ratio


def _parse_aec_residual_tail_ms(value: str) -> int:
    try:
        tail = int(value)
    except ValueError as exc:
        raise ValueError(
            f"SCARECROW_AEC_RESIDUAL_TAIL_MS must be an integer, got {value!r}"
        ) from exc
    if tail < 10:
        raise ValueError(
            "SCARECROW_AEC_RESIDUAL_TAIL_MS must be at least 10 (one AEC frame), "
            f"got {value!r}"
        )
    return tail


def _parse_pdf_render_timeout_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise ValueError(
            f"SCARECROW_PDF_RENDER_TIMEOUT_SECONDS must be a number, got {value!r}"
        ) from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(
            "SCARECROW_PDF_RENDER_TIMEOUT_SECONDS must be a positive, finite "
            f"number, got {value!r}"
        )
    return seconds


@dataclass
class Config:
    """Application configuration.

    All fields have defaults matching the original module-level constants so
    existing ``config.FOO`` references continue to work via the module-level
    ``config`` instance below.  Constructors that need to be testable accept a
    ``Config`` parameter so tests can override values without monkeypatching
    globals.
    """

    # Audio settings
    SAMPLE_RATE: int = 16000  # 16kHz — required by parakeet-mlx
    # Sole host gate for active system routing; stays False until owner acceptance.
    ROUTING_HOST_GATE_OPEN: bool = False
    RECORDING_SAMPLE_RATE: int = 48000  # 48kHz recording; downsampled to 16kHz for STT
    CHANNELS: int = 1
    SUBTYPE: str = "PCM_16"

    # Parakeet settings (Apple Silicon GPU via MLX)
    PARAKEET_MODEL: str = "mlx-community/parakeet-tdt-1.1b"

    # Batch interval (seconds)
    # Seeds UI countdown display only; VAD controls actual drain timing
    BATCH_INTERVAL: int = 5

    # Mic VAD — tuned via multi-session WER sweep (2026-04-05)
    # Chosen from a local VAD sweep (2026-04-05; report kept out of the repo)
    MIC_GAIN: float = 1.0  # input gain multiplier (1.0 = no change)
    # Make-up gain while another app's call voice processing quiets the
    # built-in mic (scarecrow/mic_call_mode.py); set live by the capture monitor.
    MIC_CALL_MODE_GAIN: float = 1.0
    VAD_SILENCE_THRESHOLD: float = 0.003  # RMS below this counts as silence
    MIC_VAD_FLOOR_HISTORY_SECONDS: float = 30.0
    MIC_VAD_MAX_THRESHOLD: float = 0.010
    MIC_VAD_NOISE_MULTIPLIER: float = DEFAULT_VAD_NOISE_MULTIPLIER
    VAD_MIN_SILENCE_MS: int = 1250  # consecutive silence before triggering drain
    VAD_MAX_BUFFER_SECONDS: int = 30  # hard drain if no silence found by this point
    # Signal-level AEC (scarecrow/aec_capture.py, default-on) cancels speaker
    # bleed before VAD ever sees the mic signal, so this cap applies uniformly
    # regardless of sys-audio activity. Raw bleed can still keep mic VAD from
    # finding silence, so a run could hit this cap as one giant batch.
    VAD_POLL_INTERVAL_MS: int = 150  # how often to check for silence
    VAD_MIN_SPEECH_RATIO: float = 0.15
    # Consecutive low-floor-qualifying drains required before the low-floor
    # rescue (see batching.py's _soft_drain_mic) actually submits to STT.
    # Continuous low-level noise/residual bleed can clear the rescue's
    # ratio-based gate on EVERY drain (observed live: 100% of mic drains for
    # a full session), which is indistinguishable from a single buffer's
    # perspective; requiring sustained evidence across multiple consecutive
    # drains separates that from real, multi-second quiet speech without
    # guessing a new energy threshold.
    VAD_LOW_FLOOR_STREAK: int = field(
        default_factory=lambda: _parse_vad_low_floor_streak(
            os.environ.get("SCARECROW_VAD_LOW_FLOOR_STREAK", "4")
        )
    )
    # Absolute per-buffer aggregate-energy floor for the mic gate (Cluster 2
    # Task A1.2). Wired into gating logic by A1.3 (batching.py's
    # ``BatchCoordinator._mic_abs_floor_gate_helper``, mic-side mirror of
    # the sys ``_sys_gate_helper`` from B1.3). The shipped default ``0.002``
    # is an *active* gate (A1.4/A1.5 measurement, A2.6 activation): buffers
    # whose MEAN chunk energy is below this floor are suppressed as
    # near-silence. ``0.0`` is the disable override — drained-buffer RMS is
    # always >= 0, so a floor of 0.0 never rejects a buffer. Do not describe
    # 0.002 as inert; that was the pre-activation default.
    # A0.5a's energy-separability diagnostic (fixed-window, length-matched
    # control, see scripts/fixtures/aec-corpus/A0.5a-energy-separability-
    # verdict.md) found per-buffer MEAN energy separates continuous AEC
    # bleed from real quiet speech much more cleanly than PEAK/max_e at this
    # granularity (bleed window MEAN max 0.003716 vs speech window MEAN min
    # 0.001160, J=0.95, zero false positives at 95% speech retention; PEAK's
    # best split still leaks ~2% bleed) -- A1.3's gate compares against
    # MEAN per that finding (``sum(chunk_energies) / len(chunk_energies)``)
    # unless A1.4's own A/B measurement says otherwise.
    VAD_MIC_ABS_ENERGY_FLOOR: float = field(
        default_factory=lambda: _parse_vad_mic_abs_energy_floor(
            os.environ.get("SCARECROW_VAD_MIC_ABS_ENERGY_FLOOR", "0.002")
        )
    )

    # Residual-echo discount for the mic VAD energy (TASKS.md row 0t,
    # 2026-09-05; ``ResidualEchoReference`` in audio_util.py). Only the AEC
    # path uses these: each post-AEC chunk is scored by
    # ``max(0, cleaned_rms - LEAK_RATIO * trailing_max(far_rms, TAIL_MS))``
    # before it reaches the silence scan and the gates above, so residual
    # speaker bleed that AEC3 leaves behind no longer counts as speech.
    # The 200 ms envelope covers the 117 ms acoustic delay measured in the
    # 2026-09-04 replay. The ratio was recalibrated from the 2026-09-06 owner
    # acceptance session: at 0.25, playback-only frames cleared the 15%
    # speech-ratio gate (12.0%) while the owner's speech over playback stayed
    # eligible (19.6%). The original delayed, time-varying 3-37% residual
    # fixture also remains fully suppressed. This replaces 0.5, which erased
    # the owner's speech along with the echo. ``0.0`` disables the discount.
    AEC_RESIDUAL_LEAK_RATIO: float = field(
        default_factory=lambda: _parse_aec_residual_leak_ratio(
            os.environ.get("SCARECROW_AEC_RESIDUAL_LEAK_RATIO", "0.25")
        )
    )
    # Trailing window (ms) over which the far-end envelope is held. Must
    # cover the acoustic delay plus reverberant tail; 200 ms = 20 AEC frames.
    AEC_RESIDUAL_TAIL_MS: int = field(
        default_factory=lambda: _parse_aec_residual_tail_ms(
            os.environ.get("SCARECROW_AEC_RESIDUAL_TAIL_MS", "200")
        )
    )

    # System audio VAD — Process Tap values.
    # Normal drains use a bounded noise-relative boundary. Device refresh keeps
    # the PM-8 threshold and ratio gate for valid energies; malformed input
    # fails closed.
    SYS_GAIN: float = 1.0  # Process Tap signal is well-scaled; no attenuation needed
    SYS_VAD_SILENCE_THRESHOLD: float = 0.002  # lower bound for normal relative VAD
    SYS_VAD_MAX_THRESHOLD: float = 0.010  # upper bound for noise-relative threshold
    SYS_VAD_REFRESH_SILENCE_THRESHOLD: float = 0.010  # preserved PM-8 baseline
    SYS_VAD_MIN_SILENCE_MS: int = 1250  # tuned via sweep (2026-04-09)
    SYS_VAD_MIN_BUFFER_SECONDS: float = 2.0
    SYS_VAD_MAX_BUFFER_SECONDS: int = 5  # hard drain for responsive continuous speech
    SYS_VAD_MIN_SPEECH_RATIO: float = (
        0.05  # reject silence-only buffers (e.g. paused audio)
    )
    SYS_VAD_MAX_STATIONARY_ENERGY: float = 0.010  # stationary noise ceiling

    # Writer thread queue size (bounded to prevent unbounded memory growth)
    # ~12.5 seconds of audio at 48kHz with 1024-sample blocks
    WRITER_QUEUE_SIZE: int = 600

    # Minimum seconds between transcript dividers
    DIVIDER_INTERVAL: int = 60

    # Auto-segmentation — rotate audio files at this interval
    SEGMENT_DURATION_SECONDS: int = field(
        default_factory=lambda: _parse_segment_duration_seconds(
            os.environ.get("SCARECROW_SEGMENT_DURATION_SECONDS", "3600")
        )
    )

    # Storage
    DEFAULT_RECORDINGS_DIR: Path = field(
        default_factory=lambda: _parse_recordings_dir(
            os.environ.get("SCARECROW_DEFAULT_RECORDINGS_DIR")
        )
    )

    # Obsidian sync — copy summaries to vault. Empty string or "none" via
    # SCARECROW_OBSIDIAN_VAULT_DIR disables sync (see _parse_obsidian_vault_dir).
    OBSIDIAN_VAULT_DIR: Path | None = field(
        default_factory=lambda: _parse_obsidian_vault_dir(
            os.environ.get("SCARECROW_OBSIDIAN_VAULT_DIR")
        )
    )

    # Summarizer (local LLM). GGUF via llama-cpp-python is the CANONICAL, supported
    # backend: same model (Gemma 4 26B-A4B MoE), migrated MLX → GGUF/llama.cpp in
    # the system-wide standardization on llama.cpp (a runtime/quant change, not a
    # model swap; the model-study verdict kept Gemma for summarization). The old
    # mlx-vlm backend was removed (mlx-vlm 0.6.4 could not load the Gemma family);
    # a leftover "mlx" setting reads as "gguf".
    SUMMARIZER_BACKEND: str = field(
        default_factory=lambda: _parse_summarizer_backend(
            os.environ.get("SCARECROW_SUMMARIZER_BACKEND", "gguf")
        )
    )  # always "gguf"
    # Optional loopback service adapters ("ollama" | "lmstudio") are selected only
    # by an explicit _create_backend(adapter) call; these never change the default.
    SUMMARIZER_SERVICE_ENDPOINT: str | None = field(
        default_factory=lambda: _parse_service_endpoint(
            os.environ.get("SCARECROW_SUMMARIZER_SERVICE_ENDPOINT")
        )
    )
    SUMMARIZER_SERVICE_MODEL: str = field(
        default_factory=lambda: os.environ.get(
            "SCARECROW_SUMMARIZER_SERVICE_MODEL", ""
        ).strip()
    )
    # Primary GGUF: resolved directly from the HF cache by repo + filename via
    # huggingface_hub (no snapshot-hash hardcoding). Google's QAT Q4_0 build.
    SUMMARIZER_GGUF_REPO_ID: str = field(
        default_factory=lambda: os.environ.get(
            "SCARECROW_SUMMARIZER_GGUF_REPO_ID",
            "google/gemma-4-26B-A4B-it-qat-q4_0-gguf",
        )
    )
    SUMMARIZER_GGUF_FILENAME: str = field(
        default_factory=lambda: os.environ.get(
            "SCARECROW_SUMMARIZER_GGUF_FILENAME", "gemma-4-26B_q4_0-it.gguf"
        )
    )
    # Standard local-models filename: the repaired GGUF now lives on-disk at
    # ~/models/gemma-4-repaired/<this> (root overridable via LOCAL_MODELS_DIR;
    # see summarizer._resolve_standard_gguf). Resolved BEFORE the HF-cache
    # glob fallback but AFTER the explicit SCARECROW_SUMMARIZER_GGUF_* config
    # above. Distinct from SUMMARIZER_GGUF_FILENAME (the HF-artifact name used
    # by the legacy HF-cache fallback) — do not collapse the two.
    SUMMARIZER_GGUF_STD_FILENAME: str = field(
        default_factory=lambda: os.environ.get(
            "SCARECROW_SUMMARIZER_GGUF_STD_FILENAME",
            "gemma-4-26B_q4_0-it-2026-07-15-repaired.gguf",
        )
    )
    # Fallback glob over the HF hub cache when the repo+file above is absent
    # (e.g. benchmark builds). Matched case-INSENSITIVELY, so this uppercase
    # "-GGUF" still finds Google's lowercase "-gguf" repo directory.
    SUMMARIZER_MODEL_PATTERN: str = "*gemma-4-*-GGUF"  # GGUF fallback pattern
    SUMMARIZER_OUTPUT_BUDGET: int = 4096  # max tokens for summary output
    SUMMARIZER_CHARS_PER_TOKEN: int = 4  # rough heuristic for token estimation
    # KV-cache sizing is driven by n_ctx (see summarizer._compute_ctx_size, which
    # already budgets SUMMARIZER_OUTPUT_BUDGET); llama.cpp keeps its default f16
    # KV cache.

    # Diarization (pyannote-audio, optional)
    DIARIZATION_MODEL: str = "pyannote/speaker-diarization-3.1"
    DIARIZATION_DEVICE: str = "mps"  # MPS default; CPU fallback on failure

    # Live speaker detection while recording (scarecrow/live_speaker_detection).
    # Cluster bar = speaker library DEFAULT_T_LOW (0.55): the library's floor for
    # "plausibly the same voice". Change bar = DEFAULT_T_HIGH (0.70): the same
    # confidence the library needs to auto-name, required before a detection may
    # contradict a human correction or move a cluster centroid.
    LIVE_SPEAKER_DETECTION: bool = field(
        default_factory=lambda: (
            os.environ.get("SCARECROW_LIVE_SPEAKER_DETECTION", "true").strip().lower()
            not in {"0", "false", "no", "off"}
        )
    )
    # Open-set detection only; with Participants entered the roster bars apply
    # (ROSTER_JOIN / ROSTER_CHANGE in live_speaker_roster_detection).
    LIVE_SPEAKER_CLUSTER_THRESHOLD: float = 0.55
    LIVE_SPEAKER_CHANGE_THRESHOLD: float = 0.70
    # Mid-line speaker splits (scarecrow/live_speaker_detection). Default on;
    # the literal "0" (or false/no/off) disables split detection and ops.
    LIVE_SPLIT_ENABLED: bool = field(
        default_factory=lambda: (
            os.environ.get("SCARECROW_LIVE_SPLIT", "true").strip().lower()
            not in {"0", "false", "no", "off"}
        )
    )

    # Live running summary while recording (scarecrow/live_summary). Default
    # on; the literal "0" (or false/no/off) disables it. The GGUF defaults to
    # the post-stop summarizer's repaired Gemma 4 26B on disk (see
    # _default_summarizer_gguf_path); the post-stop summary stays authoritative.
    LIVE_SUMMARY: bool = field(
        default_factory=lambda: (
            os.environ.get("SCARECROW_LIVE_SUMMARY", "true").strip().lower()
            not in {"0", "false", "no", "off"}
        )
    )
    LIVE_SUMMARY_GGUF: Path = field(
        default_factory=lambda: _parse_live_summary_gguf(
            os.environ.get("SCARECROW_LIVE_SUMMARY_GGUF")
        )
    )

    # Confirmed earlier recordings are bounded again at rendering time; these
    # environment settings tune the normal limits without exceeding the
    # frozen 8,000-char post-stop or 12 KiB live-rebase ceilings.
    PRIOR_CONTEXT_POSTSTOP_MAX_CHARS: int = field(
        default_factory=lambda: _parse_prior_context_chars(
            os.environ.get("SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS", "8000"),
            "SCARECROW_PRIOR_CONTEXT_POSTSTOP_MAX_CHARS",
            8000,
        )
    )
    PRIOR_CONTEXT_LIVE_MAX_CHARS: int = field(
        default_factory=lambda: _parse_prior_context_chars(
            os.environ.get("SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS", "2400"),
            "SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS",
            12 * 1024,
        )
    )

    # PDF report generation on session end (Task 5)
    PDF_REPORT_ENABLED: bool = field(
        default_factory=lambda: _parse_pdf_report_enabled(
            os.environ.get("SCARECROW_PDF_REPORT_ENABLED", "true")
        )
    )

    # Signal-level AEC (Stage C) — mic+tap aggregate + AEC3 cleans the mic
    # column before STT. DEFAULT ON: after owner hardware validation (bleed
    # eliminated on a real session, near-end speech preserved under
    # double-talk) this replaced the transcript-level EchoFilter as the sole
    # echo defense. Note: AEC is invisible to Bluetooth-*speaker* output latency
    # (below the HAL), so echo is uncancelled there — use built-in speakers or
    # BT headphones (which the mic can't hear) for echo-free capture.
    # Opt-in debug/diagnostic flag to gate post-AEC corpus capture hooks.
    # OFF by default so existing behavior remains unchanged.
    AEC_CAPTURE_CORPUS: bool = field(
        default_factory=lambda: _parse_aec_capture_corpus(
            os.environ.get("SCARECROW_AEC_CAPTURE_CORPUS", "false")
        )
    )

    # Subprocess-isolated PDF render (Task 18) — hard kill timeout so a
    # pathological/slow WeasyPrint render can't block process exit.
    PDF_RENDER_TIMEOUT_SECONDS: float = field(
        default_factory=lambda: _parse_pdf_render_timeout_seconds(
            os.environ.get("SCARECROW_PDF_RENDER_TIMEOUT_SECONDS", "60.0")
        )
    )


# Module-level instance — all existing ``config.FOO`` references resolve here.
config = Config()

# ---------------------------------------------------------------------------
# Backwards-compatible module-level names (PEP 562)
# ``from scarecrow.config import SAMPLE_RATE`` (and similar) keeps working by
# forwarding lookups of missing module attributes to the ``config`` singleton
# below, instead of hand-maintaining a mirror assignment per field. Python
# only calls this for names absent from the module's real namespace, so it
# fires for every ``Config`` field and never shadows a real module global
# (``Config``, ``config``, the ``_parse_*`` helpers, etc.).
# ---------------------------------------------------------------------------


def __getattr__(name: str):
    try:
        return getattr(config, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
