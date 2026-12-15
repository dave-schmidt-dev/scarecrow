"""Transcription model selection for ``component_settings``.

Extends ``component_settings`` additively via ``transcription_action`` so model
selection inherits generation fencing, bounded deadlines, and the single
settings slot without blocking active audio capture. Scarecrow never installs
model files: Cohere Nano Q4 is selectable once the speech daemon reports its
files ``installed``, and the card shows the install command until then.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from typing import Any

from scarecrow import config as _config_module
from scarecrow.runtime_protocol import CommandName
from scarecrow.transcription_models import (
    CATALOGUE,
    COHERE_INSTALL_COMMAND,
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    clear_cohere_failure,
    is_known_transcription_model_key,
    last_cohere_failure,
    resolve_transcription_model,
)

log = logging.getLogger(__name__)

_FIELDS = {
    "transcription_action",
    "transcription_model",
    "expected_transcription_revision",
}
_ACTIONS = ("read", "recheck", "select")
_ASSET_AVAILABILITY = {
    "installed": "ready",
    "partial": "partial",
    "missing": "not_installed",
    "invalid": "invalid",
}
# A typed load failure outranks a capabilities answer of ``installed``.
_FAILURE_AVAILABILITY = {
    "cohere_assets_missing": "not_installed",
    "cohere_assets_invalid": "invalid",
    "cohere_runtime_missing": "update_required",
    "cohere_unknown_model": "update_required",
    "cohere_worker_failed": "update_required",
}
_COHERE_FIELDS = (
    "availability",
    "asset_state",
    "install_command",
    "failure_code",
    "error",
    "recovery_action",
)


def default_daemon_capabilities(timeout: float = 10.0) -> Mapping[str, Any] | None:
    """Query ``speech_stack.client.capabilities`` lazily."""
    from speech_stack import client

    probe = getattr(client, "capabilities", None)
    if not callable(probe):
        return None
    return probe(timeout=timeout)


def evaluate_cohere_readiness(
    capabilities: Mapping[str, Any] | None,
) -> tuple[str, str, str | None]:
    """Derive ``(availability, asset_state, recovery_action)``.

    Args:
        capabilities: Result of ``speech_stack.client.capabilities``, or ``None``
            when talking to an older daemon.

    Returns:
        ``availability`` is one of ``ready``, ``not_installed``, ``partial``,
        ``invalid`` or ``update_required``. ``recovery_action`` is ``None`` when
        ready, ``install_model`` when the owner must install the files, and
        ``update_worker`` when the daemon cannot report or run Cohere.
    """
    if not isinstance(capabilities, Mapping) or capabilities.get("schema") != 1:
        return ("update_required", "unknown", "update_worker")
    stt_models = capabilities.get("stt_models")
    cohere = capabilities.get("cohere")
    if (
        not isinstance(stt_models, list)
        or COHERE_MODEL_ID not in stt_models
        or not isinstance(cohere, Mapping)
        or cohere.get("runtime_ready") is not True
    ):
        return ("update_required", "unknown", "update_worker")
    assets = cohere.get("assets")
    raw = assets.get(COHERE_MODEL_ID) if isinstance(assets, Mapping) else None
    asset_state = raw if raw in _ASSET_AVAILABILITY else "missing"
    availability = _ASSET_AVAILABILITY[asset_state]
    recovery = None if availability == "ready" else "install_model"
    return (availability, asset_state, recovery)


def transcription_request_fields(command) -> set[str]:
    """Validate a transcription settings request and return allowed fields."""
    payload = command.payload
    if (
        command.name is not CommandName.COMPONENT_SETTINGS
        or "transcription_action" not in payload
    ):
        return set()
    action = payload.get("transcription_action")
    if (
        action not in _ACTIONS
        or "template_action" in payload
        or "connection_action" in payload
    ):
        raise ValueError("invalid transcription settings request")
    model_key = payload.get("transcription_model")
    revision = payload.get("expected_transcription_revision")
    if action == "select":
        if (
            not is_known_transcription_model_key(model_key)
            or type(revision) is not int
            or not 0 <= revision < 2**53
        ):
            raise ValueError("invalid transcription selection request")
    elif model_key is not None or revision is not None:
        raise ValueError("unexpected transcription model fields")
    return set(_FIELDS)


def transcription_model_work(
    runtime, command, store, token, *, publication=None, job=None
) -> dict[str, object]:
    """Handle read/recheck/select requests.

    ``publication`` is the runtime's commit fence (deadline, generation and
    shutdown checks held around the atomic rename). ``job`` receives a renderer
    so a selection that commits just as the bridge deadline expires still
    reports its committed result. Capabilities are read here, on the settings
    worker thread, and never on the Record start path.
    """
    payload = command.payload
    action = payload["transcription_action"]
    remaining = max(0.2, min(10.0, token.deadline - time.monotonic() - 0.05))

    if action == "recheck":
        clear_cohere_failure()

    error: str | None = None
    try:
        caps = runtime.probe_transcription_capabilities(timeout=remaining)
    except Exception as exc:
        caps = None
        error = str(exc)[:256] or "Speech daemon is unavailable."
    availability, asset_state, recovery = evaluate_cohere_readiness(caps)
    failure = last_cohere_failure()
    if failure is not None and failure in _FAILURE_AVAILABILITY:
        availability = _FAILURE_AVAILABILITY[failure]
        recovery = (
            "update_worker" if availability == "update_required" else "install_model"
        )
    cohere_view: dict[str, Any] = {
        "availability": availability,
        "asset_state": asset_state,
        "install_command": COHERE_INSTALL_COMMAND
        if recovery == "install_model"
        else None,
        "failure_code": failure,
        "error": error,
        "recovery_action": recovery,
    }
    parakeet_snapshot = resolve_transcription_model(PARAKEET_KEY, _config_module.config)

    def render(status, code, recovery_action, revision, selected_key):
        result = runtime._dispatch_components(command)
        result.pop("request_id", None)
        result.pop("generation", None)
        active = runtime.active_transcription_snapshot()
        result["transcription_model"] = {
            "status": status,
            "code": code,
            "recovery_action": recovery_action,
            "revision": revision,
            "selected": selected_key,
            "active": None
            if active is None
            else {"key": active.key, "title": CATALOGUE[active.key].title},
            "applies_to": "next_recording",
            "choices": [
                {
                    "key": PARAKEET_KEY,
                    "title": CATALOGUE[PARAKEET_KEY].title,
                    "caption": CATALOGUE[PARAKEET_KEY].caption,
                    "model": parakeet_snapshot.model,
                    "revision": None,
                },
                {
                    "key": COHERE_KEY,
                    "title": CATALOGUE[COHERE_KEY].title,
                    "caption": CATALOGUE[COHERE_KEY].caption,
                    "model": COHERE_MODEL_ID,
                    "revision": COHERE_REVISION,
                },
            ],
            "cohere": {k: cohere_view[k] for k in _COHERE_FIELDS},
        }
        return result

    if job is not None:
        job["transcription_render"] = render

    status = "ok"
    code: str | None = None
    recovery_action: str | None = None
    if action == "select":
        target_key = payload["transcription_model"]
        expected_revision = payload["expected_transcription_revision"]
        if target_key == COHERE_KEY and availability != "ready":
            status = "refused"
            recovery_action = recovery
            code = recovery
        else:
            try:
                new_rev = store.save_transcription_model(
                    target_key,
                    expected_revision=expected_revision,
                    publication=publication,
                )
                status = "saved" if new_rev != expected_revision else "unchanged"
                runtime._set_cached_transcription_model_key(target_key)
            except ValueError as exc:
                if str(exc) != "Stale settings revision":
                    raise
                status = "stale"
                code = "stale"

    revision, selected_key = store.transcription_model_snapshot(lock=False)
    runtime._set_cached_transcription_model_key(selected_key)
    return render(status, code, recovery_action, revision, selected_key)
