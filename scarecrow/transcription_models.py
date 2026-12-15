"""Transcription model catalogue, response validation, and session snapshots."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow import config as _config_module
from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.session_layout import TRANSCRIPTION_MODEL

if TYPE_CHECKING:
    from scarecrow.config import Config

log = logging.getLogger(__name__)

PARAKEET_KEY = "parakeet-1.1b"
COHERE_KEY = "cohere-nano-q4"
DEFAULT_TRANSCRIPTION_MODEL_KEY = PARAKEET_KEY

COHERE_MODEL_ID = "cohere-transcribe-2.0-nano-q4"
COHERE_REVISION = "eca8f6ddd116824c1f1c1b98bbf8742d90f1c8df"
# The files are installed from Terminal; Scarecrow never downloads them.
COHERE_INSTALL_COMMAND = (
    f"~/.venvs/speech/bin/python -m speech_stack.model_assets install {COHERE_MODEL_ID}"
)

TRANSCRIPTION_MODEL_CAPABILITY = "transcription_model_v1"

# The daemon names every "cannot serve this model" failure ``cohere_<reason>:``
# (runtime or assets missing/invalid, unknown model, worker failure). One
# pattern classifies them all, so no call site keeps its own list of codes.
COHERE_ERROR_PREFIXES: tuple[str, ...] = (
    "cohere_runtime_missing:",
    "cohere_assets_missing:",
    "cohere_assets_invalid:",
    "cohere_unknown_model:",
    "cohere_worker_failed:",
)
# Shorter buffers are answered without running the model.
MODEL_BACKED_MIN_SECONDS = 0.1
_COHERE_CODE = re.compile(r"cohere_[a-z0-9_]+\Z")

_MAX_SNAPSHOT_BYTES = 8192


@dataclass(frozen=True, slots=True)
class TranscriptionModelChoice:
    """Catalogue metadata for one selectable speech-to-text model."""

    key: str
    title: str
    caption: str
    revision: str | None = None


@dataclass(frozen=True, slots=True)
class TranscriptionModelSnapshot:
    """Immutable start-time transcription model binding for one session."""

    key: str
    model: str
    revision: str | None = None

    def to_payload(self) -> dict[str, str | None]:
        """Serialize to the persisted per-recording JSON representation."""
        return {
            "key": self.key,
            "model": self.model,
            "revision": self.revision,
        }


CATALOGUE: dict[str, TranscriptionModelChoice] = {
    PARAKEET_KEY: TranscriptionModelChoice(
        key=PARAKEET_KEY,
        title="Parakeet 1.1B",
        caption="Recommended for limited RAM or lower resource use.",
    ),
    COHERE_KEY: TranscriptionModelChoice(
        key=COHERE_KEY,
        title="Cohere Nano Q4",
        caption="Fewer errors on our meeting replay. Uses more memory.",
        revision=COHERE_REVISION,
    ),
}


def is_known_transcription_model_key(value: object) -> bool:
    """Return True when *value* names an entry in :data:`CATALOGUE`."""
    return isinstance(value, str) and value in CATALOGUE


def resolve_transcription_model_key(raw_key: object) -> str:
    """Resolve a persisted model key, logging and defaulting on unknown values.

    Args:
        raw_key: Stored key value, or ``None`` when no preference is saved.

    Returns:
        A valid catalogue key. Unknown values always resolve to
        :data:`DEFAULT_TRANSCRIPTION_MODEL_KEY`, never to Cohere.
    """
    if raw_key is None or raw_key == PARAKEET_KEY:
        return PARAKEET_KEY
    if raw_key == COHERE_KEY:
        return COHERE_KEY
    log.warning(
        "Unknown transcription model key %r; resolving to default %s",
        raw_key,
        DEFAULT_TRANSCRIPTION_MODEL_KEY,
    )
    return DEFAULT_TRANSCRIPTION_MODEL_KEY


def resolve_transcription_model(
    raw_key: object = None,
    cfg: Config | None = None,
) -> TranscriptionModelSnapshot:
    """Resolve a model key into an immutable session snapshot.

    Args:
        raw_key: Catalogue key or ``None`` for the default model.
        cfg: Optional runtime configuration supplying ``PARAKEET_MODEL``.

    Returns:
        Frozen :class:`TranscriptionModelSnapshot` for the resolved choice.
    """
    effective_cfg = cfg or _config_module.config
    key = resolve_transcription_model_key(raw_key)
    if key == COHERE_KEY:
        return TranscriptionModelSnapshot(
            key=COHERE_KEY,
            model=COHERE_MODEL_ID,
            revision=COHERE_REVISION,
        )
    return TranscriptionModelSnapshot(
        key=PARAKEET_KEY,
        model=str(effective_cfg.PARAKEET_MODEL),
        revision=None,
    )


def snapshot_for_daemon_model(
    model_id: str | None,
    cfg: Config | None = None,
) -> TranscriptionModelSnapshot:
    """Build a snapshot from an explicit daemon model identifier."""
    effective_cfg = cfg or _config_module.config
    if model_id is None:
        return resolve_transcription_model(None, effective_cfg)
    if model_id == COHERE_MODEL_ID:
        return resolve_transcription_model(COHERE_KEY, effective_cfg)
    return TranscriptionModelSnapshot(
        key=PARAKEET_KEY,
        model=str(model_id),
        revision=None,
    )


# Persisted as a gap row's ``reason`` while a recovery action is outstanding.
UPDATE_REQUIRED_CODE = "update_required"
SNAPSHOT_INVALID_CODE = "transcription_snapshot_invalid"


def cohere_not_ready_code(exc: BaseException) -> str | None:
    """Return the stable code when the worker cannot serve Cohere right now.

    The single classifier for that condition: any ``cohere_*`` worker error,
    which includes a reply whose model or revision is not the one requested
    (reported as ``cohere_worker_failed``). The owner fixes it (install the
    files, update or restore the worker), so repair defers the slice and spends
    no attempt of its retry budget.
    """
    code = str(exc).split(":", 1)[0]
    return code if _COHERE_CODE.match(code) else None


def is_cohere_nonretryable_error(exc: BaseException) -> bool:
    """Return True when retrying *exc* now cannot help (see the classifier)."""
    return cohere_not_ready_code(exc) is not None


def is_not_ready_reason(reason: object) -> bool:
    """Return True for a persisted gap reason that defers instead of failing."""
    return isinstance(reason, str) and (
        _COHERE_CODE.match(reason) is not None
        or reason in {UPDATE_REQUIRED_CODE, SNAPSHOT_INVALID_CODE}
    )


_failure_lock = threading.Lock()
_cohere_failure: str | None = None


def note_cohere_failure(exc: BaseException) -> None:
    """Remember a typed "Cohere is not ready" failure for the Settings card.

    Capabilities can say ``installed`` while a load still fails (a file was
    damaged after the quick check). The last such code is shown with the install
    command until a Cohere reply validates or the owner rechecks.
    """
    code = cohere_not_ready_code(exc)
    if code is not None:
        global _cohere_failure
        with _failure_lock:
            _cohere_failure = code


def last_cohere_failure() -> str | None:
    """Return the last recorded Cohere not-ready code, if still outstanding."""
    with _failure_lock:
        return _cohere_failure


def clear_cohere_failure() -> None:
    """Forget the recorded Cohere failure (success or an explicit recheck)."""
    global _cohere_failure
    with _failure_lock:
        _cohere_failure = None


def _names_cohere_model(model: object) -> bool:
    """Return True when *model* names a Cohere daemon model.

    A ``parakeet-1.1b`` key must never carry a Cohere model id: repair would
    run Cohere on a Parakeet recording with no revision to check the reply.
    """
    return isinstance(model, str) and model.strip().lower().startswith("cohere")


def validate_stt_response(
    response: object,
    snapshot: TranscriptionModelSnapshot,
    *,
    audio_seconds: float | None = None,
) -> None:
    """Verify daemon response identity matches *snapshot* for pinned models.

    For a Cohere request, both ``response["model"]`` and
    ``response["model_revision"]`` must equal the session snapshot. Any
    mismatch raises ``speech_stack.client.WorkerError`` so the text is never
    accepted.

    Args:
        response: Raw reply returned by ``speech_stack.client.stt_pcm``.
        snapshot: Session snapshot used to issue the request.
        audio_seconds: Length of the audio sent. The daemon never loads the
            model for a buffer shorter than ``MODEL_BACKED_MIN_SECONDS``, so
            such a reply is identity-checked but cannot prove the files load
            and never clears a recorded asset failure.

    Raises:
        speech_stack.client.WorkerError: Model or revision did not match.
    """
    if snapshot.key != COHERE_KEY and snapshot.revision is None:
        if not _names_cohere_model(snapshot.model):
            return
        from speech_stack import client

        raise client.WorkerError(
            "cohere_worker_failed: snapshot key and model do not match the catalogue"
        )
    from speech_stack import client

    if not isinstance(response, Mapping):
        raise client.WorkerError(
            "cohere_worker_failed: daemon response is not a mapping"
        )
    actual_model = response.get("model")
    actual_revision = response.get("model_revision")
    if actual_model != snapshot.model or actual_revision != snapshot.revision:
        raise client.WorkerError(
            "cohere_worker_failed: response model or revision mismatch "
            f"(expected {snapshot.model}@{snapshot.revision}, "
            f"got {actual_model!r}@{actual_revision!r})"
        )
    if audio_seconds is None or audio_seconds >= MODEL_BACKED_MIN_SECONDS:
        clear_cohere_failure()


def write_session_transcription_model(
    session_dir: Path | str,
    snapshot: TranscriptionModelSnapshot,
) -> Path:
    """Atomically persist *snapshot* inside *session_dir* via session_layout.

    Args:
        session_dir: Recording or staged import directory.
        snapshot: Frozen start-time transcription model snapshot.

    Returns:
        The layout-resolved state-file path written.
    """
    target = TRANSCRIPTION_MODEL.at(Path(session_dir))
    payload = (
        json.dumps(snapshot.to_payload(), sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    atomic_write_bytes(target, payload, mode=0o600)
    return target


class InvalidTranscriptionSnapshotError(RuntimeError):
    """A recording's snapshot file exists but cannot be trusted.

    Only an ABSENT file means a legacy Parakeet recording. A present snapshot
    that is unreadable, malformed, oversized or names an unknown model must
    never fall back to a default: that would append text from the wrong model
    to the recording. Callers keep the audio and surface :attr:`code`.
    """

    code = SNAPSHOT_INVALID_CODE

    def __init__(self, detail: str) -> None:
        super().__init__(self.code)
        self.detail = detail


def _invalid(session_dir: Path | str, detail: str) -> InvalidTranscriptionSnapshotError:
    log.warning(
        "Invalid transcription model snapshot in %s: %s", Path(session_dir).name, detail
    )
    return InvalidTranscriptionSnapshotError(detail)


def _read_snapshot_bytes(session_dir: Path | str, path: Path) -> bytes | None:
    """Return the snapshot bytes, ``None`` when absent, else raise."""
    # O_NONBLOCK: a FIFO in place of the file must not hang repair or import;
    # the fstat check below then rejects it as not a regular file.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _invalid(session_dir, f"unreadable ({type(exc).__name__})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SNAPSHOT_BYTES:
            raise _invalid(session_dir, "not a regular file of bounded size")
        raw = os.read(fd, _MAX_SNAPSHOT_BYTES + 1)
    except OSError as exc:
        raise _invalid(session_dir, f"unreadable ({type(exc).__name__})") from exc
    finally:
        os.close(fd)
    if len(raw) > _MAX_SNAPSHOT_BYTES:
        raise _invalid(session_dir, "oversized")
    return raw


def load_session_transcription_model(
    session_dir: Path | str | None,
    cfg: Config | None = None,
) -> TranscriptionModelSnapshot:
    """Read a recording's frozen transcription model snapshot.

    A recording without the state file is a legacy Parakeet 1.1B recording.
    A file that is present must be exactly one of the two catalogue snapshots.

    Args:
        session_dir: Recording directory, or ``None`` for the default model.
        cfg: Optional configuration supplying ``PARAKEET_MODEL``.

    Returns:
        Frozen :class:`TranscriptionModelSnapshot` for the recording.

    Raises:
        InvalidTranscriptionSnapshotError: The file exists but is unreadable,
            malformed, or names an unknown key, model or revision.
    """
    effective_cfg = cfg or _config_module.config
    if session_dir is None:
        return resolve_transcription_model(None, effective_cfg)
    path = TRANSCRIPTION_MODEL.at(Path(session_dir))
    raw = _read_snapshot_bytes(session_dir, path)
    if raw is None:
        return resolve_transcription_model(None, effective_cfg)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError and UnicodeDecodeError are ValueErrors; deeply
        # nested JSON fits the byte limit and raises RecursionError.
        raise _invalid(session_dir, "malformed JSON") from exc
    if not isinstance(data, Mapping):
        raise _invalid(session_dir, "not a JSON object")
    key = data.get("key")
    model = data.get("model")
    revision = data.get("revision")
    if key == COHERE_KEY:
        if model == COHERE_MODEL_ID and revision == COHERE_REVISION:
            return TranscriptionModelSnapshot(
                key=COHERE_KEY, model=COHERE_MODEL_ID, revision=COHERE_REVISION
            )
        raise _invalid(session_dir, "Cohere model or revision does not match")
    if key == PARAKEET_KEY:
        if (
            isinstance(model, str)
            and model.strip()
            and revision is None
            # The catalogue pair: the daemon id this build selects for Parakeet.
            and model == effective_cfg.PARAKEET_MODEL
        ):
            return TranscriptionModelSnapshot(
                key=PARAKEET_KEY, model=model, revision=None
            )
        raise _invalid(session_dir, "Parakeet model or revision is malformed")
    raise _invalid(session_dir, "unknown model key")


def bind_capture_transcription_model(
    owner: object,
    session: object,
) -> TranscriptionModelSnapshot:
    """Freeze, persist, and bind the session's transcription model at Start."""
    default_cfg = getattr(owner, "_default_cfg", None)
    cfg = default_cfg() if callable(default_cfg) else _config_module.config
    runtime = getattr(owner, "_runtime", None)
    snapshot: TranscriptionModelSnapshot | None = None
    if runtime is not None:
        frozen = getattr(runtime, "pending_capture_transcription_selection", None)
        if callable(frozen):
            snapshot = frozen()
        if snapshot is None:
            reader = getattr(runtime, "transcription_model_snapshot", None)
            if callable(reader):
                snapshot = reader(cfg)
    if snapshot is None:
        snapshot = resolve_transcription_model(None, cfg)
    session_dir = getattr(session, "session_dir", None)
    if session_dir is not None:
        write_session_transcription_model(session_dir, snapshot)
    ensure = getattr(owner, "_ensure_transcriber", None)
    transcriber = ensure() if callable(ensure) else getattr(owner, "_transcriber", None)
    derive = getattr(transcriber, "for_session", None)
    if callable(derive):
        # A fresh transcriber per session: a batch queued by the previous
        # session keeps that session's model and callbacks.
        owner._transcriber = derive(snapshot)  # type: ignore[attr-defined]
        return snapshot
    setter = getattr(transcriber, "set_model_snapshot", None)
    if callable(setter):
        setter(snapshot)
    return snapshot
