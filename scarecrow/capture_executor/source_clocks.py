"""Owner identity binding for every raw archive resource/segment."""

from __future__ import annotations

import uuid
from pathlib import Path

from scarecrow.source_sample_clock import ClockContext, canonical_digest


def bind_source_clock(owner, resource, session, source, *, segment=1):
    """Bind a raw-source epoch; cleaned AEC output is never mapped."""
    binder = getattr(owner, "live_turn_sink", None)
    recording_id = binder.live_recording_id if binder is not None else None
    bind = getattr(resource, "bind_source_clock", None)
    if recording_id is None or not callable(bind):
        return
    existing = getattr(resource, "_clock_context", None)
    if existing is not None:
        if (existing.recording_id, existing.source, existing.segment_id) != (
            recording_id,
            source,
            str(segment),
        ):
            raise ValueError("resource source-clock identity reuse")
        return
    rate = getattr(resource, "_sample_rate", owner._default_cfg().RECORDING_SAMPLE_RATE)
    channels = getattr(resource, "_channels", 1)
    context = ClockContext(
        recording_id=recording_id,
        capture_generation=owner._capture_generation + (0 if owner._recording else 1),
        source=source,
        segment_id=str(segment),
        audio_asset_id=Path(resource._output_path).stem,
        clock_epoch_id=uuid.uuid4().hex,
        sample_rate=int(rate),
        channel_layout=tuple(f"ch{i}" for i in range(channels)),
        config_digest=canonical_digest({"rate": rate, "channels": channels}),
        routing_revision=None,
        aec_revision=None,
        resource_incarnation=f"{source}-{uuid.uuid4().hex}",
    )
    bind(context, registry=getattr(session, "archive_registry", None))


def bind_aec_support_clock(owner, resource, session):
    """Supply typed support ownership; AEC qualifies its actual rate after open."""
    binder = getattr(owner, "live_turn_sink", None)
    recording_id = binder.live_recording_id if binder is not None else None
    registry = getattr(session, "archive_registry", None)
    bind = getattr(resource, "bind_support_archive", None)
    if (
        recording_id is None
        or registry is None
        or session is None
        or not callable(bind)
    ):
        return
    bind(
        session.session_dir,
        recording_id,
        registry,
        owner._capture_generation + (0 if owner._recording else 1),
    )


def bind_source_factories(owner, session):
    """Cover every owner rebuild path without moving its lifecycle effects.

    Controls and topology retain their existing factories, now tagged before
    their start call. Each new session replaces closures over the prior address.
    """
    from scarecrow.session.archive_spans import ASSET_RE

    for attribute, source in (
        ("_recorder_factory", "mic"),
        ("_sys_capture_factory", "sys"),
    ):
        original = getattr(owner, attribute)
        own_wrapper = getattr(original, "_scarecrow_clock_factory", None)
        if isinstance(own_wrapper, tuple) and own_wrapper[0] is original:
            original = own_wrapper[1]

        def make_factory(original_factory, source_name):
            from functools import wraps

            @wraps(original_factory)
            def factory(*args, **kwargs):
                current_session = owner.session
                if (
                    current_session is None
                    and owner.live_turn_sink.live_recording_id
                    == session.session_dir.name
                ):
                    current_session = session
                path = Path(
                    kwargs["output_path"] if "output_path" in kwargs else args[0]
                )
                match = ASSET_RE.fullmatch(path.stem)
                if (
                    match is None
                    or current_session is None
                    or path.parent.resolve() != current_session.session_dir.resolve()
                ):
                    raise ValueError("archive replacement address mismatch")
                resource = original_factory(*args, **kwargs)
                bind_source_clock(
                    owner,
                    resource,
                    current_session,
                    source_name,
                    segment=int(match.group(2) or "1"),
                )
                return resource

            factory._scarecrow_clock_factory = (factory, original_factory)
            return factory

        setattr(owner, attribute, make_factory(original, source))
