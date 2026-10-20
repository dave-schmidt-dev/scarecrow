"""Same-tap qualification producer for app-level routing (REAL-ROUTE M2).

``qualify_same_tap`` is the only production code that may let an owner claim
``_qualified_app_audio_route = "same-tap"``. It proves, with read-only HAL
queries, that the handle is the process's own freshly allocated mic+tap
aggregate and that its tap still carries the global empty-exclude description
Scarecrow created. It never writes ``tdsc``, creates a tap or opens a stream.

The host gate is checked before anything else: with the gate closed (the
shipped default) the function returns ``None`` without a single HAL read, so a
gate-closed build behaves exactly as it did before this module existed.
Qualification is advisory evidence only. The binding receipt, writer-clock
evidence and the gate itself are still required before any filter applies.
"""

from __future__ import annotations

import hashlib
import logging

from scarecrow.tap_routing_binding import CATapRoutingBinding, _declared_native_api

log = logging.getLogger(__name__)

ROUTE_SAME_TAP = "same-tap"
_CANDIDATE_DOMAIN = b"scarecrow.same-tap-candidate.v1"


def candidate_id(
    *, tap_uuid: str, aggregate_uid: str, capture_generation: int, build_id: str
) -> str:
    """Derive the 40-hex-character candidate id for one tap in one generation.

    The id changes with the tap, its aggregate, the capture generation and the
    build, so evidence from an earlier tap or generation can never match a
    later one (``routing_activation.binding_reason`` compares it exactly).

    Args:
        tap_uuid: UUID of the process tap the id binds to.
        aggregate_uid: UID of the private aggregate that holds that tap.
        capture_generation: Capture generation the tap serves.
        build_id: Identifier of the running build.

    Returns:
        Lowercase hexadecimal string of length 40.
    """
    digest = hashlib.sha256()
    for part in (
        _CANDIDATE_DOMAIN,
        tap_uuid.encode(),
        aggregate_uid.encode(),
        str(capture_generation).encode(),
        build_id.encode(),
    ):
        digest.update(len(part).to_bytes(4, "big"))
        digest.update(part)
    return digest.hexdigest()[:40]


def _gate_open(cfg: object | None) -> bool:
    if cfg is None:
        from scarecrow import config

        cfg = config.config
    return getattr(cfg, "ROUTING_HOST_GATE_OPEN", False) is True


def _own_handle(handle: object) -> bool:
    """True only for the live ``MicTapHandle`` this process allocated."""
    from scarecrow import audio_tap

    return (
        type(handle) is audio_tap.MicTapHandle
        and audio_tap._active_mic_tap_handle is handle
    )


def _topology_is_owned(api: object, handle: object) -> bool:
    """Aggregate holds exactly the mic sub-device and this tap, mic as master."""
    topology = api.aggregate_composition(handle.aggregate_id)
    if not isinstance(topology, dict):
        return False
    subdevices = topology.get("subdevices", ())
    taps = topology.get("taps", ())
    return (
        topology.get("uid") == handle.aggregate_uid
        and topology.get("master") == handle.mic_uid
        and tuple(item.get("uid") for item in subdevices) == (handle.mic_uid,)
        and tuple(item.get("uid") for item in taps) == (handle.tap_uuid,)
    )


def _description_is_baseline(api: object, handle: object) -> bool:
    """Tap still reads as the global, empty-exclude description we created."""
    description = api.read_description(handle.tap_id)
    fields = CATapRoutingBinding._read_fields(description)
    return (
        fields["tap_uuid"] == handle.tap_uuid
        and fields["bundle_ids"] == ()
        and fields["exclusive"] is True
        and tuple(description.processes()) == ()
    )


def qualify_same_tap(
    handle: object,
    api: object,
    *,
    capture_generation: int,
    build_id: str,
    cfg: object | None = None,
) -> tuple[str, str] | None:
    """Qualify the owner's own mic+tap handle for same-tap app routing.

    Every check must hold, in this order, and any failure (including an
    unexpected exception) yields ``None``:

    1. the host gate is open (checked first; closed means zero HAL reads);
    2. ``api`` is the unmodified native ``LazyCoreAudioTapAPI``;
    3. ``handle`` is the live ``MicTapHandle`` this process allocated;
    4. the OS supports bundle-ID routing (macOS 26 or later);
    5. the aggregate holds exactly the mic sub-device plus this tap;
    6. the tap's ``tdsc`` reads back as the global empty-exclude description.

    Args:
        handle: Candidate ``MicTapHandle``.
        api: Property bridge used for the read-only queries.
        capture_generation: Generation of the capture the tap will serve.
        build_id: Identifier of the running build.
        cfg: Config carrying ``ROUTING_HOST_GATE_OPEN``; the module config
            when omitted.

    Returns:
        ``("same-tap", candidate_id)`` when qualified, otherwise ``None``.
    """
    try:
        if not _gate_open(cfg):
            return None
        if not _declared_native_api(api) or not _own_handle(handle):
            return None
        if (
            type(capture_generation) is not int
            or capture_generation < 0
            or not isinstance(build_id, str)
            or not build_id
        ):
            return None
        if not api.supports_bundle_routing():
            return None
        if not _topology_is_owned(api, handle):
            return None
        if not _description_is_baseline(api, handle):
            return None
        return ROUTE_SAME_TAP, candidate_id(
            tap_uuid=handle.tap_uuid,
            aggregate_uid=handle.aggregate_uid,
            capture_generation=capture_generation,
            build_id=build_id,
        )
    except Exception:
        log.debug("Same-tap qualification unavailable", exc_info=True)
        return None
