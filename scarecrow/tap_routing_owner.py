"""Owner-admitted inventory and same-owned-tap routing operations."""

from __future__ import annotations

import threading

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.inventory_read_refresh import InventoryReadRefresh


class OwnerTapRouting:
    """Policy binding diagnostics under an existing capture/lifecycle authority.

    The native binder requires owner-admitted, live-qualified same-tap routing.
    Synthetic adapters retain diagnostic-only evidence. Observer callbacks mark
    work; the existing poll/command path refreshes under COMMAND admission.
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
        # and its current system-source writer ledger. Host qualification stays
        # separate, and no fixture readback can activate production output.
        self._binding_receipt = None
        self._expected_binding = None
        self._clock_ledger = None
        # The tdsc fields behind the current receipt, for same-tap re-qualify.
        self._verified_description = None
        self._production_inventory = False
        self._read_refresh = InventoryReadRefresh(lambda: self.owner._monotonic())
        self._filter_attempted = False
        self._baseline_restored = False

    def host_gate_open(self) -> bool:
        """Whether the owner's own config opens the host routing gate."""
        try:
            return self.owner._default_cfg().ROUTING_HOST_GATE_OPEN is True
        except Exception:
            return False

    def supports_bundle_routing(self) -> bool:
        """Whether the bound API reports a host that can filter by bundle id."""
        try:
            return self.adapter.api.supports_bundle_routing() is True
        except Exception:
            return False

    def install_production_inventory(self) -> bool:
        """Replace the provider-less default with the production observers.

        Called once from ``bind_runtime`` so the picker can list apps before any
        recording. It attaches observers with ``start(refresh=False)`` and makes no
        HAL query. Nothing is installed while the host gate is closed, on a host
        before macOS 26, for a fixture adapter, or over an injected provider.
        Returns whether the production inventory is now installed.
        """
        with self._lock:
            if self._production_inventory:
                return True
            owner = self.owner
            if (
                self._closed
                or self.adapter.fixture_only
                or owner._app_inventory.has_provider
                or not self.host_gate_open()
                or not self.supports_bundle_routing()
            ):
                return False
            inventory = self._build_production_inventory()
            if inventory is None:
                return False
            old_inventory, owner._app_inventory = owner._app_inventory, inventory
            self._production_inventory = True
        old_inventory.close()
        return True

    def _build_production_inventory(self):
        """Build and start the one production cache, or ``None`` on failure."""
        from scarecrow.audio_app_inventory import (
            subscribe_process_list,
            subscribe_workspace,
        )
        from scarecrow.tap_routing_binding import (
            observed_inventory,
            strict_process_observations,
        )

        inventory = observed_inventory(
            provider=strict_process_observations,
            process_subscribe=subscribe_process_list,
            workspace_subscribe=subscribe_workspace,
            on_change=self.request_refresh,
        )
        try:
            inventory.start(refresh=False)
            if inventory._started:
                return inventory
        except Exception:
            pass
        inventory.close()
        return None

    def bind_existing(self, handle, resource_current) -> None:
        """Borrow identity without taking the AEC's destruction ownership."""
        from scarecrow.audio_tap import existing_tap_binding

        boundary = getattr(self.owner, "_system_boundary", None)
        if boundary is not None:
            boundary.revoke_intake()
        with self._lock:
            self._baseline_restored = False
            self._verified_description = None
            try:
                self._binding = existing_tap_binding(handle)
            except (RuntimeError, ValueError):
                self._binding = None
            self._resource_current = resource_current
            self._diagnostic = {"state": "unavailable"}

    def clear_qualification(self) -> None:
        """Revoke same-tap qualification and its candidate id on the owner.

        Called on every tap or aggregate teardown, rebuild, rotation, recovery
        tier and close, before any new handle is bound, so a stale candidate
        can never qualify a different tap. Receipts and restore bookkeeping are
        left alone: they are bound to the old candidate id and stop matching.
        """
        self.owner._qualified_app_audio_route = None
        self.owner._routing_candidate_id = ""

    def qualify(self, handle, *, verified=None) -> None:
        """Re-derive qualification for ``handle`` (a no-op while the gate is closed).

        ``verified`` lets a kept tap that still reads exactly that filter qualify
        (``requalify_in_place``). Never raises: any failure leaves the owner
        unqualified.
        """
        from scarecrow import __version__
        from scarecrow.tap_route_qualification import qualify_same_tap

        owner = self.owner
        try:
            # Startup binds the aggregate before the generation counter advances.
            generation = int(owner._capture_generation) + (
                0 if getattr(owner, "_recording", False) else 1
            )
            result = qualify_same_tap(
                handle,
                self.adapter.api,
                capture_generation=generation,
                build_id=f"scarecrow-{__version__}",
                cfg=owner._default_cfg(),
                verified=verified,
            )
        except Exception:
            result = None
        if result is not None:
            owner._qualified_app_audio_route, owner._routing_candidate_id = result

    def requalify_in_place(self) -> None:
        """Clear, then re-qualify the unchanged live handle after rotation or tier 1.

        Those events keep the tap and aggregate, so the owner's AEC handle is
        re-checked from scratch. A tap carrying a filter re-qualifies only if it
        still reads back exactly the filter behind the current receipt (owner
        decision a, 2026-10-20). That receipt is then dropped and a refresh is
        requested, so system audio stays fenced until a new reconcile re-verifies
        the readback and re-admits through the current writer. Any other
        description stays unqualified (fail closed).
        """
        self.clear_qualification()
        handle = getattr(getattr(self.owner, "_aec_capture", None), "_handle", None)
        if handle is None:
            return
        with self._lock:
            verified = self._verified_description
            if verified is not None and (
                not verified.filtered or self._binding_receipt is None
            ):
                verified = None
            if verified is not None:
                # Dropped before re-qualifying, so no reader ever pairs the old
                # receipt with the (identical) re-derived candidate id.
                self._binding_receipt = None
        self.qualify(handle, verified=verified)
        if (
            verified is None
            or getattr(self.owner, "_qualified_app_audio_route", None) != "same-tap"
        ):
            return
        self.request_refresh()

    def preferences_changed(self, token, preferences) -> None:
        """Use current COMMAND admission or queue intent for the owner worker.

        The preference store caller has already revoked the changed full
        revision. HAL effects require the coordinator's current worker authority.
        """
        boundary = getattr(self.owner, "_system_boundary", None)
        if boundary is not None:
            with boundary._lock:
                boundary._recovery_used = boundary._recovery_pending = False
        runtime = self.owner._capture_controls_runtime
        lease = runtime.lifecycle.active if runtime is not None else None
        if (
            token is not None
            and lease is not None
            and lease.token is token
            and token.kind is OperationKind.COMMAND
            and not lease.expired
            and runtime.lifecycle.accepting
            and getattr(self.owner, "current_operation_token", None) is token
        ):
            self._install_boundary(preferences)
            self.reconcile(token, preferences)
        else:
            with self._lock:
                if not self._closed:
                    self._requested += 1

    def _install_boundary(self, preferences):
        from scarecrow.system_routing_boundary import install_boundary

        install_boundary(self.owner, preferences)

    def request_refresh(self, *, recovery=False) -> None:
        """Immediately revoke local permission and coalesce owner work without I/O."""
        boundary = getattr(self.owner, "_system_boundary", None)
        if boundary is not None:
            boundary.revoke_intake()
            if not recovery:
                with boundary._lock:
                    boundary._recovery_used = boundary._recovery_pending = False
        with self._lock:
            if not self._closed:
                self._requested += 1

    def flush_requested(self) -> None:
        """Use the existing coordinator/executor; never wait on the poll thread."""
        runtime = self.owner._capture_controls_runtime
        with self._lock:
            if (
                self._closed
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
            preferences = self.owner._preferences_store.snapshot()
            self._install_boundary(preferences)
            if self.adapter.fixture_only:
                self.owner._app_inventory.refresh()
            return self.reconcile(token, preferences)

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
        from dataclasses import replace

        from scarecrow.routing_activation import BindingReceipt
        from scarecrow.tap_routing import (
            SelfIdentityProof,
            TapIdentity,
            compile_description,
        )

        unavailable = {
            "state": "unavailable",
            "evidence_kind": (
                "injected-hal-fixture" if self.adapter.fixture_only else "unqualified"
            ),
        }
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
            needs_restore = self._binding_receipt is not None or self._filter_attempted
            self._binding_receipt = self._expected_binding = self._clock_ledger = None
            self._verified_context = self._verified_description = None
            self._diagnostic = unavailable
        try:
            if not self.adapter.fixture_only:
                # No real query until an admitted owner explicitly holds a live
                # qualification (``tap_route_qualification``) and requests a
                # filtered transition; default all mode stays independent.
                if (
                    getattr(self.owner, "_qualified_app_audio_route", None)
                    != "same-tap"
                ):
                    return unavailable
                if preferences.routing_mode == "all" and not needs_restore:
                    return unavailable
                if not self._prepare_inventory(token):
                    return unavailable
                inventory = self.owner._app_inventory
            desired = compile_description(
                TapIdentity(str(binding.tap_id), binding.tap_uuid),
                preferences,
                inventory,
                SelfIdentityProof(
                    inventory.self_bundle_ids, inventory.snapshot()["generation"]
                ),
                token,
            )

            if not self.adapter.fixture_only and preferences.routing_mode == "all":
                desired = replace(desired, bundle_ids=(), exclusive=True)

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

            expected = None
            if self.adapter.fixture_only:
                result = self.adapter.verify(binding, desired, current)
            else:
                expected = BindingReceipt(
                    candidate_id=getattr(self.owner, "_routing_candidate_id", ""),
                    tap_id=binding.tap_id,
                    tap_uuid=binding.tap_uuid,
                    aggregate_id=binding.aggregate_id,
                    preferences_revision=preferences.revision,
                    inventory_revision=desired.inventory_revision,
                    inventory_generation=desired.inventory_generation,
                    capture_generation=capture_generation,
                    restoration_verified=True,
                    operation_id=token.operation_id,
                    operation_generation=token.generation,
                )
                if preferences.routing_mode != "all":
                    self._filter_attempted = True
                    self._baseline_restored = False
                result = self.adapter.verify_production(
                    binding, desired, current, expected=expected
                )
            with self._lock:
                if current():
                    self._binding_receipt = result.pop("receipt", None)
                    self._expected_binding = expected
                    if self._binding_receipt is not None:
                        from scarecrow.tap_route_qualification import (
                            VerifiedDescription,
                        )

                        self._verified_description = VerifiedDescription(
                            result["tap_uuid"],
                            tuple(result["bundle_ids"]),
                            result["exclusive"],
                        )
                    if preferences.routing_mode == "all" and expected is not None:
                        from scarecrow.routing_activation import binding_reason

                        if binding_reason(self._binding_receipt, expected) is None:
                            self._filter_attempted = False
                            self._baseline_restored = True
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

    def _admitted(self, token) -> bool:
        """Whether ``token`` is the current, unexpired COMMAND lease."""
        runtime = self.owner._capture_controls_runtime
        lease = runtime.lifecycle.active if runtime is not None else None
        return (
            lease is not None
            and lease.token is token
            and not lease.expired
            and runtime.lifecycle.accepting
            and token.kind is OperationKind.COMMAND
            and self.owner._monotonic() < token.deadline
        )

    def _prepare_inventory(self, token):
        """Refresh the production cache installed at bind, under admission."""
        if not self._admitted(token) or not self._production_inventory:
            return False
        inventory = self.owner._app_inventory
        if not inventory._started:
            return False
        inventory.refresh()
        self._read_refresh.checked()
        return inventory.snapshot()["availability"] == "available"

    def refresh_inventory_for_read(self) -> bool:
        """Refresh the production cache for an admitted snapshot read, idle or live.

        Runs inside the calling command's own COMMAND lease, never from an
        observer callback or the capture poll, so the picker lists running apps
        before recording and keeps each app's activity current during it. It
        makes no query while the host gate is closed. The cadence and the
        activity-only/membership routing live in ``InventoryReadRefresh``.
        Returns whether a query ran.
        """
        with self._lock:
            if self._closed or not self._production_inventory:
                return False
        if not self.host_gate_open():
            return False
        inventory = self.owner._app_inventory
        token = getattr(self.owner, "current_operation_token", None)
        if token is None or not inventory._started or not self._admitted(token):
            return False
        return self._read_refresh.run(
            inventory,
            recording=bool(getattr(self.owner, "_recording", False)),
            direct_ok=self._inventory_free_to_republish,
            on_drift=self.request_refresh,
        )

    def _inventory_free_to_republish(self) -> bool:
        """Whether a full inventory refresh cannot disturb routing evidence.

        True only in All mode with no filter applied, attempted or awaiting
        restore: a full refresh moves the revision and generation that an applied
        filter's receipt is fenced to.
        """
        with self._lock:
            if (
                self._busy
                or self._binding_receipt is not None
                or self._filter_attempted
            ):
                return False
        try:
            return self.owner._preferences_store.snapshot().routing_mode == "all"
        except Exception:
            return False

    def admit_boundary(self, token, preferences):
        from scarecrow.routing_activation import admit_owner_boundary

        return admit_owner_boundary(self, token, preferences)

    def activation(self, clocks=None) -> dict:
        """Active-routing decision; the host gate comes only from the owner config.

        A native binding receipt, independent expected owner context and matching
        producer-minted clock evidence are all required. Inventory, preferences,
        session and resource changes revoke forwarded evidence. The owner-held
        host gate remains a separate requirement; synthetic evidence never applies.
        """
        from scarecrow.tap_routing import TapRoutingFixture

        gate = self.host_gate_open()
        # A fixture may exercise readback and PCM causality, never publish an
        # applied production state, even when a test supplies an open config.
        gate = gate and not self.adapter.fixture_only
        with self._lock:
            receipt, ledger = self._binding_receipt, self._clock_ledger
            verified = self._verified_context
            if self._closed or receipt is None or verified is None:
                receipt = ledger = None
            else:
                try:
                    expected = self._expected_binding
                    if expected is None:
                        raise ValueError("independent expected owner context absent")
                    current = (
                        getattr(self.owner, "_capture_generation", None),
                        expected.inventory_revision,
                        expected.inventory_generation,
                        expected.preferences_revision,
                    )
                    if not self.adapter.fixture_only:
                        capture = getattr(self.owner, "_sys_capture", None)
                        if ledger is not None and (
                            capture is None
                            or ledger is not capture.source_clock_ledger
                            or ledger.context.capture_generation
                            != expected.capture_generation
                            or ledger.context.routing_revision
                            != str(expected.preferences_revision)
                        ):
                            raise ValueError("current system writer epoch absent")
                        snapshot = self.owner._app_inventory.snapshot()
                        if (
                            snapshot["availability"] != "available"
                            or snapshot["revision"] != expected.inventory_revision
                            or snapshot["generation"] != expected.inventory_generation
                            or self.owner._preferences_store.snapshot().revision
                            != expected.preferences_revision
                            or getattr(self.owner, "_session", None) is not verified[0]
                            or not getattr(self.owner, "_recording", False)
                            or not self._resource_current()
                        ):
                            raise ValueError("owner context no longer current")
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
            expected_binding=self._expected_binding,
            ledger=ledger,
            host_gate_open=gate,
        )

    def diagnostic(self) -> dict:
        """Return sanitized readback diagnostics while owner context stays current.

        This describes binding evidence only; applied routing also needs native
        receipt provenance, expected owner context, producer clocks and host gate.
        """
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
        boundary = getattr(self.owner, "_system_boundary", None)
        if boundary is not None:
            boundary.revoke_intake()
        self.clear_qualification()
        with self._lock:
            self._closed = True
            self._diagnostic = {"state": "unavailable"}
