"""Voices Settings commands over the canonical reference store.

These are extra actions of ``recording_voice_reference``; there is no second
settings database. Every mutation is refused while Voices is disabled, so a
rollback leaves the library file byte-for-byte as it was.
"""

from __future__ import annotations

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.voice_reference_store import ReferenceError, VoiceReferenceStore

LIBRARY_SCHEMA = "voice_library_v1"
MANAGE_ACTIONS = frozenset(
    {
        "library",
        "rename",
        "set_color",
        "set_remember",
        "reassign",
        "remove",
        "import_preview",
        "import_confirm",
    }
)
_MAX_TEXT = 128
_KEYS = {
    "library": set(),
    "rename": {"label", "name"},
    "set_color": {"label", "color"},
    "set_remember": {"remember_on"},
    "reassign": {"label", "to_label", "confirmed"},
    "remove": {"label", "confirmed"},
    "import_preview": {"entries"},
    "import_confirm": {"entries", "preview_digest", "confirmed"},
}


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not 0 < len(value.encode()) <= _MAX_TEXT:
        raise ReferenceError(f"{key} must be a bounded non-empty string")
    return value


def library_snapshot(store: VoiceReferenceStore, *, enabled: bool) -> dict:
    """Read-only view: names, vector-free references, colors, preference."""
    return {
        "schema": LIBRARY_SCHEMA,
        "enabled": enabled,
        "revision": store.revision,
        "remember_on": store.remember_on(),
        "names": store.names(),
        "colors": store.colors(),
        "references": store.summary(),
        "removed": store.removed(),
    }


def manage_reference(
    store: VoiceReferenceStore, payload: dict, *, enabled: bool
) -> dict:
    """Run one management action; raises on any refusal, never partly applies."""
    action = payload.get("action")
    # Type first: membership on an unhashable value would itself raise TypeError.
    if not isinstance(action, str) or action not in _KEYS:
        raise ReferenceError("unknown voice management action")
    if set(payload) - {"action"} != _KEYS[action]:
        raise ReferenceError(f"{action} takes exactly {sorted(_KEYS[action])}")
    if action == "library":
        return library_snapshot(store, enabled=enabled)
    if not enabled:
        raise RuntimeCommandError(RuntimeErrorCode.UNAVAILABLE, "Voices is disabled")
    if action == "set_remember":
        store.set_remember_on(payload["remember_on"])
    elif action == "rename":
        store.rename(_text(payload, "label"), _text(payload, "name"))
    elif action == "set_color":
        store.set_color(_text(payload, "label"), payload["color"])
    elif action == "reassign":
        store.reassign(
            _text(payload, "label"),
            _text(payload, "to_label"),
            confirmed=payload["confirmed"],
        )
    elif action == "remove":
        store.remove(_text(payload, "label"), confirmed=payload["confirmed"])
    elif action == "import_preview":
        return {
            "schema": "voice_import_preview_v1",
            **store.import_preview(payload["entries"]),
        }
    else:
        applied = store.import_confirm(
            payload["entries"],
            preview_digest=_text(payload, "preview_digest"),
            confirmed=payload["confirmed"],
        )
        return {"schema": "voice_import_confirm_v1", "applied": applied}
    return library_snapshot(store, enabled=enabled)
