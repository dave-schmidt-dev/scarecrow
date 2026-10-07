"""Far-sink tee wiring, aggregate gap accounting, and device-topology identity.

``AudioPlane`` owns the helpers ``scarecrow.app.ScarecrowApp`` used to point
the stable far-frame tee at the current system-audio writer, to account for
the intentional archive holes punched by tier-2 AEC recovery and by device
switches, and to answer "which CoreAudio devices are *ours*" so the topology
staleness compare never mistakes the app's own re-minted aggregate for an
external hot-plug (INV-9's single-tap identity question).

Extracted from ``scarecrow/app.py`` (Phase 7.1 of the ScarecrowApp
decomposition — the continuation of the closed 2026-07-18 plan, which shipped
``batching``/``devices``/``capture``/``shutdown`` and explicitly scoped out
signal-level AEC. The AEC + device-topology supervision extracted here and in
7.2 is the mass that grew into ``app.py`` *after* that plan closed, largely
with the 2026-08-07 unified-aggregate change). Behavior-preserving over
``de442c5``: every method body is a verbatim port of the app.py method it
replaces — see each docstring for the exact origin line range.

Textual-free (``batching.py``-style bindings class): ``scarecrow.devices`` is
a real module-level import; ``Session`` and ``devices.DeviceTopology`` appear
only under ``TYPE_CHECKING`` for type hints. This module never touches
Textual, an App, or a reactive.

State ownership: this module owns NO ScarecrowApp state. The two init-time
constants (``sys_audio_enabled``, ``far_sink_holder``) are captured by value
because neither is ever reassigned after ``__init__`` (app.py:517, 622);
everything else that can be swapped at runtime — the session, the elapsed
clock, and all four capture/handle slots — is read live through a provider
lambda, per the binding-lifetime footgun documented on
``BatchCoordinatorBindings``. ``snapshot_device_topology`` RETURNS its
baseline instead of assigning ``_ca_device_count``/``_ca_device_uids``; the
app applies it, keeping the ``capture.py`` "module computes, app owns state"
split. ``_tee_sample_rate``/``_sys_device_id`` deliberately stay on the app
for now — ``_start_recording`` writes the former and ``ContextMenuScreen``
reads the latter, so their ownership is settled in 7.2 together with the
recovery state machines that dominate them.

INV-3: ``run_teardown_off_loop`` is injected, not reimplemented —
``ScarecrowApp._run_teardown_off_loop`` remains the sole off-loop dispatch
chokepoint. This module only supplies blocking bodies that already ran on a
worker thread pre-extraction.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

from scarecrow import devices

if TYPE_CHECKING:
    from scarecrow.session import Session

log = logging.getLogger(__name__)

# app.py origin: ScarecrowApp._SELF_OWNED_AUDIO_UID_PREFIXES (3469-3472).
# Moved to module scope with the two classmethods that were its only readers.
SELF_OWNED_AUDIO_UID_PREFIXES: tuple[str, ...] = (
    "com.scarecrow.mictap-",
    "com.scarecrow.tap-",
)


@dataclass(frozen=True, slots=True)
class DeviceBaseline:
    """One CoreAudio topology baseline: external count + self-excluded UIDs.

    app.py origin: ``_snapshot_device_topology`` assigned ``_ca_device_count``
    and ``_ca_device_uids`` directly. This names the pair so the computation
    can move while the app keeps owning the two attributes. A ``None`` return
    from ``snapshot_device_topology`` (not a ``DeviceBaseline`` with ``None``
    fields) is the enumeration-failure case, preserving the original
    reset-BOTH-baselines-to-None contract.
    """

    count: int
    uids: frozenset[str]


@dataclass(slots=True)
class AudioPlaneBindings:
    """Callbacks + injected dependencies for AudioPlane.

    ``BatchCoordinatorBindings``-style: a plain data holder, no behavior.

    Binding lifetime: ``sys_audio_enabled`` and ``far_sink_holder`` are
    captured BY VALUE because app.py assigns each exactly once, in
    ``__init__`` (517 and 622 respectively) and never again. Every other
    injected piece of app state is a PROVIDER (``lambda: self._x``) because
    it is reassigned at runtime — the capture slots by every recovery,
    rotation, and device-switch path, ``session``/``elapsed`` per session and
    per tick. Binding one of those by value would silently freeze this module
    against a stale object, which is the exact footgun called out on
    ``BatchCoordinatorBindings``.
    """

    # ScarecrowApp._sys_audio_enabled — init-time constant (app.py:517).
    sys_audio_enabled: bool
    # ScarecrowApp._far_sink_holder — the stable FarFrameSinkHolder built once
    # in __init__ (app.py:622). The holder OBJECT never changes; only its
    # ``.target`` is swapped, which is the whole point of the holder.
    far_sink_holder: object
    # Live providers for state reassigned after __init__.
    session: Callable[[], Session | None]
    elapsed: Callable[[], int]
    aec_capture: Callable[[], object | None]
    sys_capture: Callable[[], object | None]
    audio_recorder: Callable[[], object | None]
    mic_tap_handle: Callable[[], object | None]
    # ScarecrowApp._warn_transcript(message, *, dedup_key=None).
    on_warning: Callable[..., None]
    # ScarecrowApp._show_error(message) — DISTINCT from on_warning.
    on_error: Callable[[str], None]
    # ScarecrowApp._set_status(message, *, error=False).
    on_status: Callable[..., None]
    # ScarecrowApp._run_teardown_off_loop(blocking, done, *, on_error, discard,
    # label) — INV-3's sole off-loop dispatch chokepoint, injected so this
    # module never dispatches its own worker.
    run_teardown_off_loop: Callable[..., None]


def self_excluded_uids(
    topo: devices.DeviceTopology,
    self_uid: str | None,
    self_device_id: int | None = None,
) -> frozenset[str]:
    """Exclude all known Scarecrow virtual-device UIDs from *topo*.

    app.py origin: ``ScarecrowApp._self_excluded_uids`` (3474-3498), a
    classmethod whose only ``cls`` use was the prefix tuple now at module
    scope.

    The aggregate is deliberately re-minted on every refresh. Filtering
    only the currently installed UID leaves the replacement UID looking
    like an external hot-plug during the handover. The namespace filter
    covers current and legacy Scarecrow virtual devices, while
    *self_uid* and *self_device_id* keep duck-typed/test handles and the
    temporary ``id:<device_id>`` fallback safe.
    """
    fallback_uid = f"id:{self_device_id}" if self_device_id is not None else None
    return frozenset(
        uid
        for uid in topo.uids
        if uid != self_uid
        and uid != fallback_uid
        and not uid.startswith(SELF_OWNED_AUDIO_UID_PREFIXES)
    )


def external_device_count(
    topo: devices.DeviceTopology,
    self_device_id: int | None = None,
) -> int:
    """Return the topology count after removing Scarecrow virtual devices.

    app.py origin: ``ScarecrowApp._external_device_count`` (3499-3515).
    """
    excluded = {
        uid for uid in topo.uids if uid.startswith(SELF_OWNED_AUDIO_UID_PREFIXES)
    }
    if self_device_id is not None:
        fallback_uid = f"id:{self_device_id}"
        if fallback_uid in topo.uids:
            excluded.add(fallback_uid)
    return max(0, topo.count - len(excluded))


class AudioPlane:
    """Far-sink tee wiring, gap accounting, and aggregate identity.

    See the module docstring for extraction context. Every method below
    documents the app.py method whose body it absorbed.
    """

    # Never-received sentinel for the diagnostic restart-phase hook. -1.0
    # distinguishes "absent / never delivered a callback" from a genuinely
    # fresh 0.0, because seconds_since_last_callback returns 0.0 as its
    # never-received sentinel on every capture class.
    _NO_CALLBACK_AGE: ClassVar[float] = -1.0

    def __init__(self, bindings: AudioPlaneBindings) -> None:
        self._bindings = bindings

    # ------------------------------------------------------------------
    # Far-sink tee target
    # ------------------------------------------------------------------

    def set_far_sink_target(self, sys_capture) -> None:
        """Atomically point the stable tee holder at the current writer.

        app.py origin: ``_set_far_sink_target`` (624-632).
        """
        b = self._bindings
        if not b.sys_audio_enabled:
            return
        target = None if sys_capture is None else sys_capture.ingest_frames
        # Default aggregate capture is legacy/unqualified. Only an explicitly
        # supplied holder boundary may enforce the new strict routing policy.
        boundary = getattr(b.far_sink_holder, "boundary", None)
        if (
            boundary is not None
            and sys_capture is not None
            and boundary.capture is not sys_capture
        ):
            boundary.quiesce("system_resource_retarget")
            boundary.bind(
                sys_capture,
                generation=boundary.generation,
                segment=boundary.segment + 1,
                revision=boundary.revision,
            )
        b.far_sink_holder.target = target
        if boundary is not None and sys_capture is not None and not boundary.known:
            # Resume only on fresh producer proof; resume() validates segment.
            proof = boundary.fresh_proof()
            if proof is not None:
                boundary.resume(proof)
            boundary.flush_events()
        if target is None:
            b.on_error("System audio unavailable (aggregate sink missing; INV-6)")

    def clear_far_sink_target(self) -> None:
        """Clear the tee holder without treating an intentional gap as loss.

        app.py origin: ``_clear_far_sink_target`` (720-724).
        """
        b = self._bindings
        if b.sys_audio_enabled:
            b.far_sink_holder.target = None

    def stop_replaced_sys_capture_off_loop(
        self, old_sys_capture, new_sys_capture, *, label: str
    ) -> None:
        """Stop a replaced tee writer off-loop and report close failures.

        app.py origin: ``_stop_replaced_sys_capture_off_loop`` (655-719).

        The holder has already been swapped when this runs, so the old writer
        can be stopped asynchronously without blocking Textual. Its durable
        close and disk-failure flags are checked in the worker and any timeout,
        failure, or exception is marshalled back as a user-visible warning.
        """
        b = self._bindings
        if (
            not b.sys_audio_enabled
            or old_sys_capture is None
            or old_sys_capture is new_sys_capture
        ):
            return

        def _stop_old_capture():
            try:
                old_sys_capture.stop()
                is_durably_closed = old_sys_capture.is_durably_closed
                disk_write_failed = old_sys_capture.disk_write_failed
            except Exception as exc:
                return "exception", exc
            if not is_durably_closed:
                return "not_durably_closed", None
            if disk_write_failed:
                return "disk_write_failed", None
            return None

        def _report_stop_failure(result) -> None:
            if result is None:
                return
            kind, _exc = result
            if kind == "not_durably_closed":
                message = (
                    "Previous system-audio capture did not close durably after "
                    "replacement (stop timeout or failure)"
                )
            elif kind == "disk_write_failed":
                message = (
                    "Previous system-audio capture reported a disk-write failure "
                    "after replacement"
                )
            else:
                message = (
                    "Could not stop previous system-audio capture after replacement"
                )
            log.warning("%s", message, exc_info=_exc if kind == "exception" else None)
            b.on_warning(message, dedup_key="sys-replacement-stop")
            b.on_status(message, error=True)

        def _on_error(exc) -> None:
            _report_stop_failure(("exception", exc))

        try:
            b.run_teardown_off_loop(
                _stop_old_capture,
                _report_stop_failure,
                on_error=_on_error,
                label=f"{label}-old-sys",
            )
        except Exception as exc:
            _on_error(exc)

    # ------------------------------------------------------------------
    # Gap accounting (tier-2 AEC recovery + device switches)
    # ------------------------------------------------------------------

    def record_aec_gap_event(self, event: dict[str, object]) -> None:
        """Log and persist one structured tee AEC gap marker.

        app.py origin: ``_record_aec_gap_event`` (725-745).
        """
        log.info(
            "aec_gap marker phase=%s gap_id=%s outcome=%s expected_frames=%s "
            "missed_frames=%s sample_rate=%s",
            event.get("phase"),
            event.get("gap_id"),
            event.get("outcome", ""),
            event.get("expected_frames"),
            event.get("missed_frames"),
            event.get("sample_rate"),
        )
        session = self._bindings.session()
        if session is not None:
            session.append_event(
                {
                    **event,
                    "elapsed": self._bindings.elapsed(),
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def record_device_switch_gap(
        self, phase: str, gap_id: str, *, outcome: str | None = None
    ) -> None:
        """Log and persist one intentional device-switch capture gap.

        app.py origin: ``_record_device_switch_gap`` (746-771).
        """
        event: dict[str, object] = {
            "type": "device_switch_gap",
            "phase": phase,
            "gap_id": gap_id,
        }
        if outcome is not None:
            event["outcome"] = outcome
        log.info(
            "device_switch_gap phase=%s gap_id=%s outcome=%s",
            phase,
            gap_id,
            outcome or "",
        )
        session = self._bindings.session()
        if session is not None:
            session.append_event(
                {
                    **event,
                    "elapsed": self._bindings.elapsed(),
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            )

    def start_aec_tee_gap(self):
        """Open accounting for the far-audio hole caused by tier-2 AEC.

        app.py origin: ``_start_aec_tee_gap`` (772-789).

        We account instead of buffering across rebuild. Before unification,
        independent system capture hid AEC recovery; after unification, each
        routine tier-2 recovery punches a hole in the archive, so the gap must
        be explicit and sample-rate based.
        """
        b = self._bindings
        sys_capture = b.sys_capture()
        if not b.sys_audio_enabled or sys_capture is None:
            return None
        boundary = getattr(b.far_sink_holder, "boundary", None)
        if boundary is not None:
            boundary.quiesce("aec_tier2")
            boundary.close_system()
        event = sys_capture.begin_aec_gap()
        if event is None:
            return None
        self.clear_far_sink_target()
        self.record_aec_gap_event(event)
        return sys_capture

    def end_aec_tee_gap(self, sys_capture, outcome: str) -> None:
        """Close a tier-2 tee gap on completion, error, or stale discard.

        app.py origin: ``_end_aec_tee_gap`` (790-797).
        """
        if sys_capture is None:
            return
        event = sys_capture.end_aec_gap(outcome)
        if event is not None:
            self.record_aec_gap_event(event)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def restart_phase_logger(self, tag: str) -> Callable[[str], None]:
        """Build an ``on_phase`` hook that times one capture's stream cycle.

        app.py origin: ``_restart_phase_logger`` (1753-1791).

        The hook is diagnostic only. It records each AEC stream boundary and
        the age of the raw-mic callback; the system-audio writer is fed by the
        same aggregate and intentionally has no independent stream-liveness
        clock to sample.

        Diagnostic only -- DEBUG-level, no behavioural effect, and the
        callee suppresses anything this raises.

        The sibling/raw captures are read LIVE inside ``_log_phase`` (via the
        binding providers), exactly as the pre-extraction closure re-read
        ``self._sys_capture``/``self._aec_capture``/``self._audio_recorder``
        on every phase call. Snapshotting them at build time would log the
        pre-restart objects.
        """
        b = self._bindings
        t0 = time.monotonic()
        sibling = "sys" if tag == "aec" else "aec"

        def _age(cap: object | None) -> float:
            # -1.0 distinguishes "absent / never delivered a callback" from a
            # genuinely fresh 0.0 -- seconds_since_last_callback returns 0.0
            # as its never-received sentinel on every capture class.
            if cap is None or not getattr(cap, "has_received_callback", False):
                return self._NO_CALLBACK_AGE
            return float(
                getattr(cap, "seconds_since_last_callback", self._NO_CALLBACK_AGE)
            )

        def _log_phase(phase: str) -> None:
            now = time.monotonic()
            sib_cap = b.sys_capture() if sibling == "sys" else b.aec_capture()
            log.debug(
                "watchdog tag=%s event=restart_phase phase=%s t=%.3f dt_ms=%.1f "
                "sib=%s sib_age=%.3f raw_age=%.3f",
                tag,
                phase,
                now,
                (now - t0) * 1000.0,
                sibling,
                _age(sib_cap),
                _age(b.audio_recorder()),
            )

        return _log_phase

    # ------------------------------------------------------------------
    # Aggregate identity + device topology
    # ------------------------------------------------------------------

    def self_aggregate_uid(self) -> str | None:
        """UID of the app's OWN mic+tap aggregate, or None if none is live.

        app.py origin: ``_self_aggregate_uid`` (3425-3448).

        The device-topology staleness compare excludes this UID from BOTH the
        baseline and the live device set, so the app rebuilding its own
        aggregate — which mints a FRESH UID every time — never reads as an
        external device swap and triggers an infinite refresh loop (CR-1).
        Sourced live from the current AEC capture so EVERY rebuild path
        (including AEC-recovery rebuilds that never touch this refresh's
        ``_done``) is covered automatically; falls back to the not-yet-consumed
        one-shot ``mic_tap_handle`` before the first session's AEC starts.
        """
        aec = self._bindings.aec_capture()
        if aec is not None:
            # getattr, not attribute access: the AEC capture is duck-typed
            # (BatchCoordinator's mic slot), so fakes/partials may omit it.
            uid = getattr(aec, "aggregate_uid", None)
            if uid:
                return uid
        handle = self._bindings.mic_tap_handle()
        if handle is not None:
            return getattr(handle, "aggregate_uid", None)
        return None

    def self_aggregate_device_id(self) -> int | None:
        """Return the live aggregate device ID when the UID read is unstable.

        app.py origin: ``_self_aggregate_device_id`` (3449-3473).

        CoreAudio UID reads can fail briefly while a private aggregate is being
        destroyed or re-enumerated. ``devices.snapshot_device_topology`` then
        keeps the device visible through a stable ``id:<device_id>`` sentinel;
        the handle's numeric aggregate ID lets the staleness check exclude that
        same app-owned device during the handover.
        """
        resources = (self._bindings.aec_capture(), self._bindings.mic_tap_handle())
        for resource in resources:
            if resource is None:
                continue
            handle = getattr(resource, "_handle", resource)
            device_id = getattr(handle, "aggregate_id", None)
            if isinstance(device_id, int):
                return device_id
        return None

    def snapshot_device_topology(self) -> DeviceBaseline | None:
        """Baseline the live CoreAudio topology (count + self-excluded UID set).

        app.py origin: ``_snapshot_device_topology`` (3516-3545), with the two
        attribute assignments lifted to the caller — the module computes, the
        app owns the state.

        Sources BOTH the count and the UID set from ONE
        ``devices.snapshot_device_topology()`` call. On enumeration failure the
        return is ``None`` and the caller resets BOTH baselines to ``None``
        (the next staleness tick re-bootstraps), preserving the old
        ``_snapshot_device_count`` None-on-exception contract. The returned UID
        baseline is self-excluded (the app's own aggregate UID removed) so a
        later self-rebuild's fresh UID doesn't read as a device swap (CR-1).
        """
        topo = devices.snapshot_device_topology()
        if topo is None:
            return None
        self_uid = self.self_aggregate_uid()
        self_device_id = self.self_aggregate_device_id()
        baseline = DeviceBaseline(
            count=external_device_count(topo, self_device_id),
            uids=self_excluded_uids(topo, self_uid, self_device_id),
        )
        log.debug(
            "CoreAudio topology baseline raw=%d external=%d self_uid=%r "
            "self_device_id=%r uids=%s",
            topo.count,
            baseline.count,
            self_uid,
            self_device_id,
            sorted(topo.uids),
        )
        return baseline
