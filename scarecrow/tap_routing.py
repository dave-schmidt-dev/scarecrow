"""Synthetic bundle routing on an existing tap, without runtime activation.

All HAL operations are explicit injections. Fixture readback is not production
routing evidence; the actual clock producer and owner activation remain absent.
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
    bundles = (
        desired.include_bundle_ids
        if not exclusive
        else tuple(
            sorted(
                self_ids
                | set(
                    desired.exclude_bundle_ids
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


class OwnerTapRouting:
    """Policy binding diagnostics under an existing capture/lifecycle authority.

    Runtime activation is unavailable in this checkpoint. Only explicit injected
    CATap fixtures may exercise the setter. Observer callbacks merely mark work;
    the owner's existing poll/command path performs refresh under COMMAND admission.
    """

    def __init__(self, owner, adapter=None) -> None:
        from scarecrow.tap_routing_binding import CATapRoutingBinding

        self.owner = owner
        self.adapter = adapter if adapter is not None else CATapRoutingBinding()
        self._binding = None
        self._resource_current = lambda: False
        self._lock = threading.RLock()
        self._busy = False
        self._closed = False
        self._requested = 0
        self._consumed = 0
        self._pending = None
        self._diagnostic = {"state": "unavailable"}
        self._verified_context = None
        # Owner-held activation evidence: this owner's own CATap readback receipt
        # and its system-source clock ledger. Neither exists in production yet.
        self._binding_receipt = None
        self._clock_ledger = None

    def bind_existing(self, handle, resource_current) -> None:
        """Borrow identity without taking the AEC's destruction ownership."""
        from scarecrow.audio_tap import existing_tap_binding

        with self._lock:
            try:
                self._binding = existing_tap_binding(handle)
            except (RuntimeError, ValueError):
                self._binding = None
            self._resource_current = resource_current
            self._diagnostic = {"state": "unavailable"}

    def request_refresh(self) -> None:
        """Coalesce process/workspace notifications without provider or HAL I/O."""
        with self._lock:
            if not self._closed:
                self._requested += 1

    def flush_requested(self) -> None:
        """Use the existing coordinator/executor; never wait on the poll thread."""
        runtime = self.owner._capture_controls_runtime
        with self._lock:
            if (
                self._closed
                or not self.adapter.fixture_only
                or self._requested == self._consumed
                or runtime is None
                or not getattr(self.owner, "_recording", False)
                or runtime.lifecycle.active is not None
                or (self._pending is not None and not self._pending.done)
            ):
                return
            requested = self._requested
            self._consumed = requested

        def admitted(token):
            self.owner._app_inventory.refresh()
            return self.reconcile(token, self.owner._preferences_store.snapshot())

        def completed(outcome):
            if not outcome.ok and outcome.error_code == "busy":
                with self._lock:
                    self._consumed = min(self._consumed, requested - 1)

        self._pending = runtime.dispatch_capture_operation(
            OperationKind.COMMAND,
            admitted,
            metadata={"routing_observation": requested},
            on_complete=completed,
        )

    def reconcile(self, token, preferences) -> dict:
        """Validate token/session/resource at every binding boundary."""
        unavailable = {"state": "unavailable", "evidence_kind": "injected-hal-fixture"}
        runtime = self.owner._capture_controls_runtime
        inventory = self.owner._app_inventory
        with self._lock:
            binding = self._binding
            if self._closed or self._busy or binding is None or runtime is None:
                return unavailable
            lifecycle = runtime.lifecycle
            session = getattr(self.owner, "_session", None)
            capture_generation = getattr(self.owner, "_capture_generation", None)
            requested = self._requested
            self._busy = True
            self._diagnostic = unavailable
        try:
            if not self.adapter.fixture_only:
                return unavailable
            desired = compile_description(
                TapIdentity(str(binding.tap_id), binding.tap_uuid),
                preferences,
                inventory,
                SelfIdentityProof(
                    inventory.self_bundle_ids, inventory.snapshot()["generation"]
                ),
                token,
            )

            def current():
                lease = lifecycle.active
                snapshot = inventory.snapshot()
                return (
                    not self._closed
                    and self._requested == requested
                    and lifecycle.accepting
                    and lease is not None
                    and lease.token is token
                    and not lease.expired
                    and token.kind is OperationKind.COMMAND
                    and lifecycle.generation == token.generation
                    and self.owner._monotonic() < token.deadline
                    and getattr(self.owner, "_recording", False)
                    and getattr(self.owner, "_session", None) is session
                    and session is not None
                    and getattr(self.owner, "_capture_generation", None)
                    == capture_generation
                    and self._binding is binding
                    and binding.resource.tap_id == binding.tap_id
                    and binding.resource.tap_uuid == binding.tap_uuid
                    and binding.resource.aggregate_id == binding.aggregate_id
                    and self._resource_current()
                    and snapshot["availability"] == "available"
                    and snapshot["revision"] == desired.inventory_revision
                    and snapshot["generation"] == desired.inventory_generation
                    and self.owner._preferences_store.snapshot().revision
                    == preferences.revision
                )

            result = self.adapter.verify(binding, desired, current)
            with self._lock:
                if current():
                    self._diagnostic = result
                    self._verified_context = (
                        session,
                        capture_generation,
                        desired.inventory_revision,
                        desired.inventory_generation,
                        preferences.revision,
                    )
                    return result
            return unavailable
        except Exception:
            return unavailable
        finally:
            with self._lock:
                self._busy = False

    def activation(self, clocks=None) -> dict:
        """Active-routing decision; the host gate comes only from the owner config.

        The binding receipt, its expectation and the clock ledger are owner-held;
        callers supply only clock receipts, which must be minted by that ledger.
        No system-source ``PassiveSourceClock`` exists yet, so production holds
        no receipt or ledger and the decision stays disabled.
        """
        gate = False
        try:
            gate = self.owner._default_cfg().ROUTING_HOST_GATE_OPEN is True
        except Exception:
            gate = False
        with self._lock:
            receipt, ledger = self._binding_receipt, self._clock_ledger
            verified = self._verified_context
            if self._closed or receipt is None or verified is None:
                receipt = ledger = None
            else:
                try:
                    current = (
                        getattr(self.owner, "_capture_generation", None),
                        receipt.inventory_revision,
                        receipt.inventory_generation,
                        receipt.preferences_revision,
                    )
                    binding = self._binding
                    if (
                        tuple(verified[1:]) != current
                        or receipt.capture_generation != current[0]
                        or binding is None
                        or (receipt.tap_id, receipt.tap_uuid, receipt.aggregate_id)
                        != (binding.tap_id, binding.tap_uuid, binding.aggregate_id)
                    ):
                        receipt = ledger = None
                except Exception:
                    receipt = ledger = None
        return TapRoutingFixture.runtime_capability(
            receipt,
            clocks,
            expected_binding=receipt,
            ledger=ledger,
            host_gate_open=gate,
        )

    def diagnostic(self) -> dict:
        """Return sanitized fixture evidence, never an applied routing claim."""
        with self._lock:
            if self._diagnostic.get("state") == "verified":
                snapshot = self.owner._app_inventory.snapshot()
                try:
                    current = (
                        getattr(self.owner, "_session", None),
                        getattr(self.owner, "_capture_generation", None),
                        snapshot["revision"],
                        snapshot["generation"],
                        self.owner._preferences_store.snapshot().revision,
                    )
                    if (
                        not getattr(self.owner, "_recording", False)
                        or snapshot["availability"] != "available"
                        or not self._resource_current()
                        or current != self._verified_context
                    ):
                        return {"state": "unavailable"}
                except Exception:
                    return {"state": "unavailable"}
            return dict(self._diagnostic)

    def close(self) -> None:
        """Fence pending results; caller retains all capture resource ownership."""
        with self._lock:
            self._closed = True
            self._diagnostic = {"state": "unavailable"}
