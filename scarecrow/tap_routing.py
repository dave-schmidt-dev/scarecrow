"""Synthetic bundle routing on an existing tap, without runtime activation.

All HAL operations are explicit injections. Fixture readback is not production
routing evidence. The real pieces live elsewhere: ``sys_audio.bind_source_clock``
produces the system-source clock, ``tap_route_qualification.qualify_same_tap``
qualifies the owner's tap, and ``tap_routing_binding`` mints the native receipt.
This module stays the synthetic model; the host gate still decides activation.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from scarecrow.audio_app_inventory import AudioAppInventory
from scarecrow.capture_lifecycle import CaptureLifecycle, OperationKind, OperationToken
from scarecrow.capture_preferences import CapturePreferences, validate_preferences


@dataclass(frozen=True, slots=True)
class TapIdentity:
    """Identity of an already supplied synthetic tap; never a resource factory."""

    tap_id: str
    tap_uuid: str


@dataclass(frozen=True, slots=True)
class SelfIdentityProof:
    """Complete fixture self/helper identities tied to an inventory generation."""

    bundle_ids: frozenset[str]
    inventory_generation: int


@dataclass(frozen=True, slots=True)
class TapDescription:
    """Injected model of bundleIDs, restoration, exclusion and unmuted fields."""

    identity: TapIdentity
    bundle_ids: tuple[str, ...]
    exclusive: bool
    process_restore_enabled: bool
    mute_behavior: int
    preferences_revision: int
    inventory_revision: int
    inventory_generation: int
    operation_generation: int


@dataclass(frozen=True, slots=True)
class InjectedHAL:
    """Setter/readback seams, with explicitly declared bundle restoration support."""

    set_description: Callable[[TapIdentity, TapDescription], None]
    read_description: Callable[[TapIdentity], TapDescription]
    bundle_ids_supported: bool = False
    process_restore_supported: bool = False


def compile_description(
    identity: TapIdentity,
    preferences: CapturePreferences,
    inventory: AudioAppInventory,
    self_proof: SelfIdentityProof,
    token: OperationToken,
) -> TapDescription:
    """Compile persistent bundle policy, independent of current PID membership."""
    snapshot = inventory.snapshot()
    if snapshot["availability"] != "available":
        raise ValueError("complete current inventory unavailable")
    self_ids = self_proof.bundle_ids
    if (
        not isinstance(self_ids, frozenset)
        or not self_ids
        or self_ids != inventory.self_bundle_ids
        or self_proof.inventory_generation != snapshot["generation"]
        or any(
            not isinstance(value, str)
            or not value
            or value.strip() != value
            or any(char.isspace() or ord(char) < 32 for char in value)
            for value in self_ids
        )
    ):
        raise ValueError("current complete self/helper identity unavailable")
    if (
        not isinstance(identity, TapIdentity)
        or not isinstance(identity.tap_id, str)
        or not identity.tap_id.strip()
        or not isinstance(identity.tap_uuid, str)
        or not identity.tap_uuid.strip()
    ):
        raise ValueError("existing tap identity unavailable")
    desired = validate_preferences(preferences.to_dict(), self_bundle_ids=self_ids)
    exclusive = desired.routing_mode != "include"
    # The picker selects top-level apps; the tap needs each app's own bundle id
    # plus every observed helper id inside it (browser and conferencing helpers).
    revision = snapshot["revision"]
    bundles = (
        inventory.routing_bundle_ids(
            desired.include_bundle_ids, expected_revision=revision
        )
        if not exclusive
        else tuple(
            sorted(
                self_ids
                | set(
                    inventory.routing_bundle_ids(
                        desired.exclude_bundle_ids, expected_revision=revision
                    )
                    if desired.routing_mode == "exclude"
                    else ()
                )
            )
        )
    )
    return TapDescription(
        identity,
        bundles,
        exclusive,
        True,
        0,
        desired.revision,
        snapshot["revision"],
        snapshot["generation"],
        token.generation,
    )


class TapRoutingFixture:
    """A fixture adapter receiving the existing lifecycle's operation authority.

    It creates no lifecycle, tap, worker or subscription. The caller owns the
    inventory's subscriptions and invokes this helper inside COMMAND admission.
    Closing the helper fences every in-flight setter/readback publication.
    """

    def __init__(
        self,
        lifecycle: CaptureLifecycle,
        inventory: AudioAppInventory,
        *,
        identity: TapIdentity | None = None,
        hal: InjectedHAL | None = None,
        fixture_only: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lifecycle = lifecycle
        self._inventory = inventory
        self._identity = identity
        self._hal = hal
        self._fixture_only = fixture_only is True
        self._clock = clock
        self._lock = threading.RLock()
        self._closed = False
        self._epoch = 0
        self._latest_revision = -1
        self._last: TapDescription | None = None
        self._hal_inflight = False

    @staticmethod
    def runtime_capability(
        binding: object = None,
        clock_evidence: object = None,
        *,
        expected_binding: object = None,
        ledger: object = None,
        host_gate_open: bool = False,
    ) -> dict:
        """Derive activation from receipts; anything short of ``active`` denies."""
        from scarecrow.routing_activation import decide_activation

        decision = (
            decide_activation(
                binding,
                clock_evidence,
                expected_binding=expected_binding,
                ledger=ledger,
                host_gate_open=host_gate_open,
            )
            if expected_binding is not None and ledger is not None
            else {
                "state": "disabled",
                "active": False,
                "reason": "no expected receipts",
            }
        )
        if decision["active"]:
            return {
                "availability": "active",
                "applied": True,
                "activation": decision,
                "timing": {"availability": "producer_receipts"},
                "unknown_reason": None,
            }
        return {
            "availability": "unsupported",
            "applied": None,
            "activation": decision,
            "timing": {
                "availability": "unavailable",
                "unknown_reason": decision["reason"],
            },
            "unknown_reason": decision["reason"],
        }

    def close(self) -> None:
        """Fence fixture results without closing caller-owned lifecycle/inventory."""
        with self._lock:
            self._closed = True
            self._epoch += 1
            self._last = None

    def _valid(
        self, token: OperationToken, description: TapDescription, epoch: int
    ) -> bool:
        lease = self._lifecycle.active
        snapshot = self._inventory.snapshot()
        return (
            not self._closed
            and epoch == self._epoch
            and self._lifecycle.accepting
            and lease is not None
            and lease.token is token
            and not lease.expired
            and token.kind is OperationKind.COMMAND
            and token.generation == self._lifecycle.generation
            and self._clock() < token.deadline
            and snapshot["availability"] == "available"
            and snapshot["revision"] == description.inventory_revision
            and snapshot["generation"] == description.inventory_generation
            and description.preferences_revision == self._latest_revision
        )

    def apply(
        self,
        token: OperationToken,
        preferences: CapturePreferences,
        self_proof: SelfIdentityProof,
    ) -> dict:
        """Set/read the same injected tap, then publish only fenced fixture evidence."""
        unavailable = {
            **self.runtime_capability(),
            "evidence_kind": "injected-hal-fixture",
        }
        if not self._fixture_only or self._hal is None or self._identity is None:
            return unavailable
        hal = self._hal
        if not (
            hal.bundle_ids_supported is True and hal.process_restore_supported is True
        ):
            return {**unavailable, "unknown_reason": "bundle restoration unavailable"}
        owns_hal = False
        try:
            description = compile_description(
                self._identity, preferences, self._inventory, self_proof, token
            )
            with self._lock:
                lease = self._lifecycle.active
                if (
                    self._hal_inflight
                    or self._closed
                    or not self._lifecycle.accepting
                    or lease is None
                    or lease.token is not token
                    or lease.expired
                    or token.kind is not OperationKind.COMMAND
                    or token.generation != self._lifecycle.generation
                    or self._clock() >= token.deadline
                ):
                    raise ValueError("fixture HAL or operation unavailable")
                if preferences.revision < self._latest_revision:
                    raise ValueError("stale preferences revision")
                self._epoch += 1
                epoch = self._epoch
                self._latest_revision = preferences.revision
                self._last = None
                if not self._valid(token, description, epoch):
                    raise ValueError("operation or observation fenced before setter")
                self._hal_inflight = owns_hal = True
            hal.set_description(self._identity, description)
            with self._lock:
                if not self._valid(token, description, epoch):
                    raise ValueError("operation or observation fenced before readback")
            actual = hal.read_description(self._identity)
            with self._lock:
                if not self._valid(token, description, epoch):
                    raise ValueError(
                        "operation or observation fenced before publication"
                    )
                # Strict field types matter: True is not the unmuted integer 0.
                if (
                    not isinstance(actual, TapDescription)
                    or actual != description
                    or type(actual.exclusive) is not bool
                    or actual.process_restore_enabled is not True
                    or type(actual.mute_behavior) is not int
                    or type(actual.preferences_revision) is not int
                    or type(actual.inventory_revision) is not int
                    or type(actual.inventory_generation) is not int
                    or type(actual.operation_generation) is not int
                ):
                    raise ValueError("same-tap bundle description readback mismatch")
                self._last = actual
                return {
                    **unavailable,
                    "fixture_availability": "verified",
                    "fixture_readback": actual,
                }
        except Exception:
            # Failure never publishes desired policy as an applied routing claim.
            return {
                **unavailable,
                "unknown_reason": "fixture routing unavailable or fenced",
            }
        finally:
            if owns_hal:
                with self._lock:
                    self._hal_inflight = False

    def snapshot(self) -> dict:
        """Return fixture-only evidence while its inventory revision is current."""
        result = {**self.runtime_capability(), "evidence_kind": "injected-hal-fixture"}
        with self._lock:
            actual = self._last
            snapshot = self._inventory.snapshot()
            if (
                not self._closed
                and self._lifecycle.accepting
                and actual is not None
                and self._lifecycle.generation == actual.operation_generation
                and snapshot["availability"] == "available"
                and snapshot["revision"] == actual.inventory_revision
                and snapshot["generation"] == actual.inventory_generation
            ):
                result.update(fixture_availability="verified", fixture_readback=actual)
        return result
