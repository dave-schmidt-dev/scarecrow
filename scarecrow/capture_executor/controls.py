"""Capture intent and authoritative control views without resource construction."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from contextlib import nullcontext, suppress
from functools import wraps

from scarecrow.audio_app_inventory import AudioAppInventory
from scarecrow.capture_preferences import (
    GAIN_PRESETS,
    CapturePreferencesStore,
)


def _adds_app_filter(changes: Mapping[str, object]) -> bool:
    """Whether a change selects Only/Except or names apps to filter."""
    if changes.get("routing_mode") in ("include", "exclude"):
        return True
    return any(
        isinstance(changes.get(field), (list, tuple)) and len(changes[field]) > 0
        for field in ("include_bundle_ids", "exclude_bundle_ids")
    )


def active_input_device_id(owner: object) -> int | None:
    """Return the pinned mic, else the device the default-following mic opened."""
    pinned = getattr(owner, "_mic_device_id", None)
    if pinned is not None:
        return pinned
    recorder = getattr(owner, "_audio_recorder", None)
    opened = getattr(recorder, "_opened_device_id", None)
    return opened if isinstance(opened, int) and not isinstance(opened, bool) else None


class CaptureControlsMixin:
    """Expose desired/applied/unsupported state on the existing capture owner."""

    def _init_capture_controls(
        self, preferences_store=None, app_inventory=None
    ) -> None:
        self._preferences_store = preferences_store or CapturePreferencesStore()
        self._app_inventory = app_inventory or AudioAppInventory()
        self._controls_lock = threading.RLock()
        self._capture_controls_runtime = None
        self._control_errors: dict[str, str] = {}
        self._desired_mutes: dict[str, bool] = {}
        self._applied_gains: dict[str, float] = {}
        from scarecrow.tap_routing_owner import OwnerTapRouting

        self._tap_routing = OwnerTapRouting(self)

    def bind_runtime(self, runtime: object) -> None:
        """Bind once to the sole lifecycle coordinator, including adapters."""
        with self._controls_lock:
            if self._capture_controls_runtime not in (None, runtime):
                raise RuntimeError("capture executor already has a runtime authority")
            self._capture_controls_runtime = runtime
            # A gate-open macOS 26+ host gets the production observers now, so the
            # picker can list apps before recording. Attaching queries nothing.
            self._tap_routing.install_production_inventory()
            self._app_inventory.start(refresh=False)
        cfg = getattr(self, "_cfg", None)
        default_cfg = getattr(self, "_default_cfg", None)
        if callable(default_cfg):
            cfg = default_cfg() if cfg is None else cfg
            root = getattr(cfg, "DEFAULT_RECORDINGS_DIR", None)
        else:
            root = None  # Generic adapters retain their own startup presentation.
        if root is not None:
            from scarecrow.pending_batch import MARKER_NAME, consume_pending_batch

            message = consume_pending_batch(root / MARKER_NAME)
            if message is not None:
                runtime.emit_status(message, warning=True)

    def app_routing_available(self) -> bool:
        """Whether Only/Except selections can ever filter system audio here.

        False when the host gate is closed, no app inventory provider exists, or
        the host is older than macOS 26 (no bundle routing). A saved include/
        exclude then only fences system audio off, so clients offer All alone.
        Persisted intent is reported, never rewritten.
        """
        routing = self._tap_routing
        return (
            routing.host_gate_open()
            and self._app_inventory.has_provider
            and routing.supports_bundle_routing()
        )

    def capture_preferences(self) -> dict[str, object]:
        """Return persisted intent, surfacing corrupt/read-denied stores."""
        self._preferences_store.self_bundle_ids |= self._app_inventory.self_bundle_ids
        return self._preferences_store.snapshot().to_dict()

    def capture_inventory(self, expected_revision=None) -> dict[str, object]:
        """Read the observation cache, first refreshing it when admitted and due."""
        CaptureControlsMixin.refresh_capture_inventory(self)
        return CaptureControlsMixin._read_inventory(self, expected_revision)

    def _read_inventory(self, expected_revision=None) -> dict[str, object]:
        """Read the observation cache without loading audio hardware."""
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise ValueError("inventory expected_revision must be nonnegative integer")
        return self._app_inventory.snapshot(expected_revision=expected_revision)

    def refresh_capture_inventory(self) -> bool:
        """Refresh the production app cache inside the calling command's admission.

        Idle or recording, at a bounded cadence (``InventoryReadRefresh``); a
        no-op without a production inventory or an admitted command. Returns
        whether a refresh ran.
        """
        return self._tap_routing.refresh_inventory_for_read()

    def update_capture_preferences(
        self, changes: Mapping[str, object], expected_revision: int
    ) -> dict[str, object]:
        """Persist intent ahead of routing receipts, but never an inapplicable filter.

        Without an app inventory provider, a new Only/Except mode or a non-empty
        app list is refused: it could only fence system audio. Production has no
        provider while ``ROUTING_HOST_GATE_OPEN`` is false, so this is the closed
        gate's refusal; injected providers keep guarded intent tests reachable.
        Gain edits and a return to All remain accepted; saved state is never
        rewritten.
        """
        if not isinstance(changes, Mapping):
            raise ValueError("changes must be an object")
        if _adds_app_filter(changes) and not self._app_inventory.has_provider:
            raise ValueError("app filtering is unavailable; choose All")
        with self._controls_lock:
            identities = self._app_inventory.self_bundle_ids
            for field in ("include_bundle_ids", "exclude_bundle_ids"):
                raw = changes.get(field, ())
                if isinstance(raw, (list, tuple)) and any(x in identities for x in raw):
                    raise ValueError("self identity cannot be selected")
            desired = self._preferences_store.update(changes, expected_revision)
            boundary = getattr(self, "_system_boundary", None)
            if boundary is not None:
                boundary.revoke_intake()
            # Gain remains the existing executor effect: no archive/VAD rewrite.
            if getattr(self, "_recording", False):
                for source in ("mic", "sys"):
                    field = f"{source}_gain"
                    if field in changes:
                        self.set_gain(source, getattr(desired, field))
            elif hasattr(self, "_default_cfg"):
                CaptureControlsMixin._reconcile_startup_gains(self)
        if getattr(self, "_system_boundary", None) is not None or set(changes) & {
            "routing_mode",
            "include_bundle_ids",
            "exclude_bundle_ids",
        }:
            self._tap_routing.preferences_changed(
                getattr(self, "current_operation_token", None), desired
            )
        return self.capture_controls_snapshot()

    def _init_system_boundary(self, system_provenance, strict_system_routing) -> None:
        """Keep ordinary PCM unqualified; enforce policy only on explicit opt-in."""
        if type(strict_system_routing) is not bool:
            raise ValueError("strict_system_routing must be a boolean")
        strict = (
            strict_system_routing
            or system_provenance is not None
            or self._preferences_store.snapshot().routing_mode != "all"
        )
        self._system_capture_mode = "strict" if strict else "legacy_unqualified"
        self._system_boundary = None
        if strict:
            from scarecrow.system_routing_boundary import (
                SystemRoutingBoundary,
                attach_boundary,
            )

            self._system_boundary = SystemRoutingBoundary(
                provenance=system_provenance,
                publish=lambda event: (
                    self._session.append_event(event)
                    if self._session is not None
                    else None
                ),
                # Explicit strict opt-in and injected provenance retain their
                # fence; only desired nonAll intent may be restored by All.
                baseline_restorable=not strict_system_routing
                and system_provenance is None,
            )
            attach_boundary(self)

    def _close_system_boundary(self, *, deadline: float | None = None) -> None:
        """Close the admitted sys resource without disturbing mic/session state."""
        boundary = self._system_boundary
        if boundary is None:
            return
        from scarecrow.system_routing_boundary import SystemRoutingBoundary

        if deadline is None:
            token = self.current_operation_token
            deadline = token.deadline if token is not None else time.monotonic() + 4.0
        if isinstance(boundary, SystemRoutingBoundary):
            boundary.close_system(deadline=deadline)
        else:
            # Injected legacy adapters predate the typed deadline contract.
            boundary.close_system()
        if self._far_sink_holder is not None:
            self._far_sink_holder.target = None
        with self._lock:
            self._sys_capture = None
            self._sync_resource_projection()

    def _resume_system_boundary(self) -> bool:
        """Resume only a fresh sys resource at an injected producer-proven offset."""
        boundary = self._system_boundary
        if boundary is None:
            return False
        token = self.current_operation_token
        deadline = token.deadline if token is not None else time.monotonic() + 4.0
        proof = boundary.fresh_proof()
        if proof is None or self._session is None:
            return False
        self._assert_hardware_open_admitted()
        if boundary.capture is not None:
            self._close_system_boundary(deadline=deadline)
            proof = boundary.fresh_proof()
            if proof is None:
                return False
        path = self._session.audio_sys_path_for_segment(proof.segment)
        # Never overwrite any previous segment, including an incomplete file.
        if path.exists():
            return False
        self._assert_hardware_open_admitted()
        capture = self._sys_capture_factory(
            output_path=path, sample_rate=proof.sample_rate
        )
        self._assert_hardware_open_admitted(resource=capture)
        capture._gain = self._default_cfg().SYS_GAIN
        try:
            boundary.bind(
                capture,
                generation=self._capture_generation,
                segment=proof.segment,
                revision=proof.routing_revision,
            )
            self._sys_capture = capture
            if not boundary.resume(proof):
                raise ValueError("fresh system source proof is stale")
            self._start_controlled_source(capture, "sys")
            self._assert_hardware_open_admitted(resource=capture)
            self._sys_capture = capture
            self._far_sink_holder.target = capture.ingest_frames
            self._sync_resource_projection()
            boundary.flush_events()
            return True
        except Exception as primary:
            try:
                self._close_system_boundary(deadline=deadline)
            except Exception as secondary:
                primary.add_note(f"system capture cleanup also failed: {secondary!r}")
                self._retain_terminal_failure(primary)
                raise primary from None
            return False

    def _reconcile_startup_gains(self) -> None:
        """Apply saved presets to construction cfg under the sole owner's locks.

        Callers hold controls before the resource lock, matching active controls.
        No recording, session event, or runtime set_gain admission is required.
        """
        with self._lock:
            desired = self._preferences_store.snapshot()
            cfg = self._default_cfg()
            for source in ("mic", "sys"):
                gain = GAIN_PRESETS[getattr(desired, f"{source}_gain")]
                setattr(cfg, "MIC_GAIN" if source == "mic" else "SYS_GAIN", gain)
                self._applied_gains[source] = gain
                self._control_errors.pop(f"{source}_gain", None)

    def _start_controlled_source(self, resource, source: str) -> None:
        """Fence retained source policy before start can synchronously deliver PCM."""
        self._assert_hardware_open_admitted()
        owner_field = {
            "mic": "_audio_recorder",
            "sys": "_sys_capture",
            "aec": "_aec_capture",
        }[source]
        uncommitted = resource is not getattr(self, owner_field, None)
        if source == "aec":
            if self._mic_muted or self._sys_muted:
                resource.pause(mic=self._mic_muted, far=self._sys_muted)
            resource.start()
            self._assert_hardware_open_admitted(
                resource=resource if uncommitted else None
            )
            return
        muted = self._desired_mutes.get(source, getattr(self, f"_{source}_muted"))
        setattr(self, f"_{source}_muted", muted)
        try:
            # Raw/system start resets its pause bit. Retain policy at callback
            # entry so the existing paused path archives silence and counts
            # progress, without stopping a PortAudio stream from its callback.
            name = "_callback" if source == "mic" else "ingest_frames"
            callback = getattr(resource, name, None)
            if callable(callback):
                pause_bit = "_paused" if hasattr(resource, "_paused") else "paused"

                # Production sources serialize resume with this same lock.
                # Lockless injected adapters retain their existing synchronous
                # callback seam; they do not gain another control authority.
                @wraps(callback)
                def guarded(*args, **kwargs):
                    resource_lock = getattr(resource, "_lock", None)
                    with resource_lock if resource_lock is not None else nullcontext():
                        if getattr(self, f"_{source}_muted"):
                            setattr(resource, pause_bit, True)
                    # Original PCM callbacks acquire the nonreentrant source
                    # lock themselves. Never hold it across callback delivery.
                    return callback(*args, **kwargs)

                setattr(resource, name, guarded)
            if muted:
                resource.pause()
            resource.start()
            self._assert_hardware_open_admitted(
                resource=resource if uncommitted else None
            )
            if muted:
                resource.pause()
        except Exception:
            self._control_errors[f"{source}_mute"] = "mute application failed"
            raise
        self._control_errors.pop(f"{source}_mute", None)

    def capture_controls_snapshot(
        self, *, routing_details_version=None
    ) -> dict[str, object]:
        """Reconcile from the resource owner, never presentation-side guesses."""
        # Before any owner lock: the idle refresh queries the HAL.
        CaptureControlsMixin.refresh_capture_inventory(self)
        with self._controls_lock, getattr(self, "_lock", self._controls_lock):
            desired = self.capture_preferences()
            cfg = getattr(self, "_cfg", None)
            gains = {}
            mutes = {}
            for source in ("mic", "sys"):
                gain = self._applied_gains.get(source)
                if cfg is not None:
                    gain = getattr(
                        cfg, "MIC_GAIN" if source == "mic" else "SYS_GAIN", None
                    )
                if source == "sys" and getattr(self, "_sys_capture", None) is not None:
                    gain = getattr(self._sys_capture, "_gain", gain)
                supports_controls = hasattr(self, "_recording")
                control_state = "pending" if supports_controls else "unsupported"
                mutes[source] = {
                    "state": "failed"
                    if f"{source}_mute" in self._control_errors
                    else "applied"
                    if supports_controls and getattr(self, "_recording", False)
                    else control_state,
                    "desired": self._desired_mutes.get(
                        source, bool(getattr(self, f"_{source}_muted", False))
                    ),
                    "applied": (
                        None
                        if f"{source}_mute" in self._control_errors
                        else getattr(self, f"_{source}_muted", None)
                    ),
                    "error": self._control_errors.get(f"{source}_mute"),
                }
                gains[source] = {
                    "state": "failed"
                    if f"{source}_gain" in self._control_errors
                    else "applied"
                    if gain == GAIN_PRESETS[desired[f"{source}_gain"]]
                    else control_state,
                    "desired": GAIN_PRESETS[desired[f"{source}_gain"]],
                    "applied": None
                    if f"{source}_gain" in self._control_errors
                    else gain,
                    "error": self._control_errors.get(f"{source}_gain"),
                }
            result = {
                "preferences": desired,
                "app_routing_available": self.app_routing_available(),
                "inventory": CaptureControlsMixin._read_inventory(self),
                "recording": bool(getattr(self, "_recording", False)),
                "paused": bool(getattr(self, "_paused", False)),
                "capture_generation": getattr(self, "_capture_generation", None),
                "active_device_id": active_input_device_id(self),
                "mute": mutes,
                "gain": gains,
                "routing": {
                    "desired": {
                        key: desired[key]
                        for key in (
                            "routing_mode",
                            "include_bundle_ids",
                            "exclude_bundle_ids",
                        )
                    },
                    "applied": None,
                    "state": "unsupported",
                    "error": "routing capability receipts unavailable",
                    "binding": self._tap_routing.diagnostic(),
                    "timing": {
                        "availability": "unavailable",
                        "unknown_reason": "source clock receipts unavailable",
                    },
                },
            }
            if routing_details_version is not None:
                if (
                    type(routing_details_version) is not int
                    or routing_details_version != 1
                ):
                    raise ValueError("routing_details_version must be integer 1")
                result["routing_details_version"] = 1
                result["routing"] = CaptureControlsMixin._routing_details(
                    self, result["routing"]
                )
            else:
                result["routing"].pop("binding", None)
            return result

    def _routing_details(self, legacy):
        """Publish only current owner-admitted binding and writer-clock evidence."""
        from dataclasses import asdict

        routing = self._tap_routing
        result = {**legacy, "receipt": None}
        capture = getattr(self, "_sys_capture", None)
        boundary = getattr(self, "_system_boundary", None)
        with routing._lock:
            gate = False
            with suppress(AttributeError, RuntimeError):
                gate = self._default_cfg().ROUTING_HOST_GATE_OPEN is True
            if gate or routing._filter_attempted:
                pending = routing._busy or (
                    routing._pending is not None and not routing._pending.done
                )
                result.update(
                    state="pending" if pending else "failed",
                    error="App selection is updating"
                    if pending
                    else "App selection is unavailable",
                )
            if capture is None or boundary is None:
                return result
            with boundary._lock:
                ack = capture.source_clock_ack
                admitted = boundary._intake_valid() and boundary.known
                decision = routing.activation(ack)
                if (
                    admitted
                    and gate
                    and getattr(self, "_qualified_app_audio_route", None) == "same-tap"
                    and decision.get("applied") is True
                    and routing._binding_receipt is not None
                    and routing._binding_receipt.evidence_kind == "catap-readback"
                    and ack is not None
                ):
                    observed = routing.diagnostic()
                    ids, exclusive = (
                        observed.get("bundle_ids"),
                        observed.get("exclusive"),
                    )
                    if (
                        observed.get("state") != "verified"
                        or not isinstance(ids, list)
                        or type(exclusive) is not bool
                    ):
                        return result
                    mode = "include" if not exclusive else "exclude" if ids else "all"
                    # The tap carries each app's helper ids too; the picker and
                    # the wire validator compare top-level selections.
                    inventory = self._app_inventory
                    applied = {
                        "routing_mode": mode,
                        "include_bundle_ids": inventory.selection_from_routing(ids)
                        if mode == "include"
                        else [],
                        "exclude_bundle_ids": inventory.selection_from_routing(
                            set(ids) - inventory.self_bundle_ids
                        )
                        if mode == "exclude"
                        else [],
                    }
                    result.update(
                        state="active",
                        error=None,
                        applied=applied,
                        receipt=asdict(routing._binding_receipt),
                        timing=ack.to_dict(),
                    )
        return result

    def close_capture_controls(self) -> None:
        """Release only injected inventory observers, never capture resources."""
        self._tap_routing.close()
        self._app_inventory.close()
