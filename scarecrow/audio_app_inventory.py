"""Bounded, injected process/workspace inventory with publication fences.

No default provider loads CoreAudio/AppKit or opens hardware. Providers deliver
complete observations; output activity is factual evidence, never inferred from
running membership. Subscription callbacks invalidate before refreshing.
"""

from __future__ import annotations

import ctypes
import os
import threading
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum

from scarecrow.capture_preferences import SELF_BUNDLE_IDS

MAX_APP_OBSERVATIONS = 512


class InventoryAvailability(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class AppObservation:
    """One provider-resolved process identity, not a persistent selection."""

    bundle_id: str | None
    pid: int
    running: bool = True
    output_active: bool | None = None
    diagnostic_reason: str | None = None

    @classmethod
    def parse(cls, value: object) -> AppObservation:
        if isinstance(value, cls):
            value = {field: getattr(value, field) for field in cls.__dataclass_fields__}
        if not isinstance(value, Mapping):
            raise ValueError("invalid app observation")
        identity = value.get("bundle_id")
        pid = value.get("pid")
        running = value.get("running", True)
        active = value.get("output_active")
        if (
            (identity is not None and not isinstance(identity, str))
            or type(pid) is not int
            or pid <= 0
            or type(running) is not bool
            or (active is not None and type(active) is not bool)
            or (not running and active is True)
        ):
            raise ValueError("invalid app identity/activity")
        reason = value.get("diagnostic_reason")
        if identity is not None and (
            not identity.strip()
            or len(identity) > 255
            or identity.strip() != identity
            or any(char.isspace() or ord(char) < 32 for char in identity)
        ):
            identity, reason = None, "unsupported audio process bundle identity"
        if identity is not None:
            reason = None
        elif reason not in (None, "unsupported audio process bundle identity"):
            raise ValueError("invalid diagnostic reason")
        return cls(identity, pid, running, active, reason)


class AudioAppInventory:
    """One observation cache, no worker or capture resource authority.

    Each subscriber accepts a zero-argument change callback and returns an
    unsubscribe function. Both process-list and workspace launch/exit seams
    are injectable. Snapshots do not start subscriptions or refresh providers.
    """

    def __init__(
        self,
        provider: Callable[[], Iterable[AppObservation]] | None = None,
        *,
        process_subscribe: Callable | None = None,
        workspace_subscribe: Callable | None = None,
        self_bundle_ids=(),
        self_pids=(),
    ) -> None:
        self._provider = provider
        self._subscribers = (process_subscribe, workspace_subscribe)
        self._self_ids = SELF_BUNDLE_IDS | frozenset(self_bundle_ids)
        self._own_pid = os.getpid()
        self._self_pids = frozenset(self_pids) | {self._own_pid}
        self._observed_self_pids: frozenset[int] = frozenset()
        self._lock = threading.RLock()
        self._generation = 0
        self._revision = 0
        self._availability = InventoryAvailability.UNAVAILABLE
        self._error: str | None = "app inventory provider unavailable"
        self._rows: tuple[AppObservation, ...] = ()
        self._unsubscribers: list[Callable] = []
        self._started = False
        self._subscription_generation = 0

    def invalidate(self) -> int:
        """Fence any in-flight observation before membership changes."""
        with self._lock:
            self._generation += 1
            self._availability = InventoryAvailability.STALE
            self._error = "app inventory changed; refresh required"
            return self._generation

    def refresh(self, *, observation_epoch: int | None = None) -> dict[str, object]:
        """Collect bounded rows then publish only for the current generation."""
        with self._lock:
            if observation_epoch is not None and (
                not self._started or observation_epoch != self._subscription_generation
            ):
                return self.snapshot()
            generation = self.invalidate()
        rows = []
        error = None
        try:
            if self._provider is None:
                raise RuntimeError("app inventory provider unavailable")
            for raw in self._provider():
                if len(rows) >= MAX_APP_OBSERVATIONS:
                    raise ValueError("app inventory exceeds capacity")
                rows.append(AppObservation.parse(raw))
            pids = [row.pid for row in rows]
            if len(set(pids)) != len(pids):
                raise ValueError("ambiguous process identity")
        except Exception:
            error = "app inventory observation unavailable"
        with self._lock:
            if generation != self._generation:
                return self.snapshot()
            # Preserve previous rows only as visibly stale/unavailable evidence.
            if error is None:
                observed_pids = {row.pid for row in rows if row.running}
                disappeared = self._observed_self_pids - observed_pids - {self._own_pid}
                self._self_pids = self._self_pids - disappeared
                self._observed_self_pids = (
                    self._observed_self_pids | (observed_pids & self._self_pids)
                ) - disappeared
                self._rows = tuple(rows)
                self._self_ids = self._self_ids | {
                    row.bundle_id
                    for row in rows
                    if row.pid in self._self_pids and row.bundle_id is not None
                }
            self._revision += 1
            self._availability = (
                InventoryAvailability.UNAVAILABLE
                if error
                else InventoryAvailability.AVAILABLE
            )
            self._error = error
            return self.snapshot()

    def start(self, *, refresh: bool = True) -> None:
        """Explicitly attach bounded change observers, without a background loop."""
        with self._lock:
            if self._started:
                return
            self._started = True
            self._subscription_generation += 1
            epoch = self._subscription_generation
            try:
                for subscribe in self._subscribers:
                    if subscribe is not None:
                        unsubscribe = subscribe(
                            lambda *_args: self._observe_change(epoch)
                        )
                        if not callable(unsubscribe):
                            raise ValueError("inventory subscription has no cleanup")
                        self._unsubscribers.append(unsubscribe)
            except Exception:
                self.close()
                self._availability = InventoryAvailability.UNAVAILABLE
                self._error = "app inventory subscription unavailable"
                return
        if refresh:
            self.refresh()

    def _observe_change(self, epoch: int) -> None:
        with self._lock:
            if not self._started or epoch != self._subscription_generation:
                return
        self.refresh(observation_epoch=epoch)

    def close(self) -> None:
        """Unsubscribe and fence outstanding membership publications."""
        with self._lock:
            callbacks, self._unsubscribers = self._unsubscribers, []
            self._started = False
            self._subscription_generation += 1
            self.invalidate()
        for unsubscribe in callbacks:
            try:
                unsubscribe()
            except Exception:
                with self._lock:
                    self._availability = InventoryAvailability.UNAVAILABLE
                    self._error = "app inventory unsubscribe unavailable"

    @property
    def has_provider(self) -> bool:
        """Whether any process observation source was injected at all."""
        return self._provider is not None

    @property
    def self_bundle_ids(self) -> frozenset[str]:
        with self._lock:
            return self._self_ids

    def snapshot(self, *, expected_revision: int | None = None) -> dict[str, object]:
        """Return cache only, distinguishing failure, stale, running and activity."""
        with self._lock:
            availability = self._availability
            error = self._error
            if expected_revision is not None and expected_revision != self._revision:
                availability = InventoryAvailability.STALE
                error = "stale app inventory revision"
            grouped: dict[str, dict[str, object]] = {}
            diagnostics = []
            for row in self._rows:
                if row.bundle_id is None:
                    diagnostics.append(
                        {
                            "bundle_id": None,
                            "pid": row.pid,
                            "running": row.running,
                            "output_active": row.output_active,
                            "selectable": False,
                            "reason": row.diagnostic_reason
                            or "unattributed audio process",
                        }
                    )
                    continue
                is_self = row.bundle_id in self._self_ids or row.pid in self._self_pids
                app = grouped.setdefault(
                    row.bundle_id,
                    {
                        "bundle_id": row.bundle_id,
                        "pids": [],
                        "running": False,
                        "output_active": None,
                        "selectable": not is_self,
                    },
                )
                app["selectable"] = app["selectable"] and not is_self
                if row.running:
                    app["pids"].append(row.pid)
                    app["running"] = True
                if row.output_active is True:
                    app["output_active"] = True
                elif row.output_active is False and app["output_active"] is None:
                    app["output_active"] = False
            for identity, app in grouped.items():
                activities = [
                    row.output_active
                    for row in self._rows
                    if row.bundle_id == identity and row.running
                ]
                if not activities:  # nothing running: unknown unless seen idle
                    app["output_active"] = (
                        None if app["output_active"] is None else False
                    )
                    continue
                app["output_active"] = (
                    True
                    if True in activities
                    else None
                    if None in activities
                    else False
                )
            return {
                "availability": availability.value,
                "revision": self._revision,
                "generation": self._generation,
                "error": error,
                "apps": [grouped[key] for key in sorted(grouped)],
                "diagnostics": diagnostics,
                "identity_matching": (
                    "exact_bundle_id; shared helpers are separate identities"
                ),
            }


def process_object_list(backend, *, require_complete: bool = False) -> list[int]:
    """Return AudioObjectIDs for all audio-capable processes on the system."""
    prop = backend.AudioObjectPropertyAddress(
        backend.PROP_PROCESS_OBJECT_LIST, backend.SCOPE_GLOBAL, backend.ELEMENT_MAIN
    )
    size = ctypes.c_uint32(0)
    if (
        backend._ca.AudioObjectGetPropertyDataSize(
            backend.SYSTEM_OBJECT, ctypes.byref(prop), 0, None, ctypes.byref(size)
        )
        != 0
    ):
        if require_complete:
            raise RuntimeError("process-list size unavailable")
        return []
    if require_complete and size.value % ctypes.sizeof(ctypes.c_uint32):
        raise RuntimeError("invalid process-list byte count")
    n = size.value // 4
    if require_complete and n > 512:
        raise RuntimeError("process inventory exceeds capacity")
    objs = (ctypes.c_uint32 * n)()
    if (
        backend._ca.AudioObjectGetPropertyData(
            backend.SYSTEM_OBJECT, ctypes.byref(prop), 0, None, ctypes.byref(size), objs
        )
        != 0
    ):
        if require_complete:
            raise RuntimeError("process-list data unavailable")
        return []
    if require_complete and size.value != ctypes.sizeof(objs):
        raise RuntimeError("process-list changed during observation")
    return list(objs)


def subscribe_workspace(callback, workspace=None):
    """Retain launch/exit notification tokens until explicit owner cleanup."""
    if workspace is None:
        from AppKit import NSWorkspace

        workspace = NSWorkspace.sharedWorkspace()
    center = workspace.notificationCenter()
    tokens = []
    alive = [True]

    def changed(_notification):
        if alive[0]:
            with suppress(Exception):
                callback()

    try:
        for name in (
            "NSWorkspaceDidLaunchApplicationNotification",
            "NSWorkspaceDidTerminateApplicationNotification",
        ):
            tokens.append(
                center.addObserverForName_object_queue_usingBlock_(
                    name, None, None, changed
                )
            )
    except Exception:
        alive[0] = False
        for token in tokens:
            center.removeObserver_(token)
        raise

    def close():
        alive[0] = False
        for token in tokens[:]:
            center.removeObserver_(token)
            tokens.remove(token)

    return close


# A failed HAL remove must retain its C callback until process exit. Its alive
# fence makes it inert; freeing a still-registered function pointer would crash.
_RETAINED_FAILED_LISTENERS = []


def subscribe_process_list(callback, backend=None):
    """Subscribe only to HAL membership; callbacks perform no property reads."""
    if backend is None:
        from scarecrow import _coreaudio as backend
    callback_type = ctypes.CFUNCTYPE(
        ctypes.c_int32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(backend.AudioObjectPropertyAddress),
        ctypes.c_void_p,
    )
    alive = [True]

    def changed(_object, _count, _addresses, _context):
        if alive[0]:
            # Never unwind a Python exception through the C callback.
            with suppress(Exception):
                callback()
        return 0

    listener = callback_type(changed)
    prop = backend.AudioObjectPropertyAddress(
        backend.PROP_PROCESS_OBJECT_LIST, backend.SCOPE_GLOBAL, backend.ELEMENT_MAIN
    )
    add = backend._ca.AudioObjectAddPropertyListener
    remove = backend._ca.AudioObjectRemovePropertyListener
    for function in (add, remove):
        function.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(type(prop)),
            callback_type,
            ctypes.c_void_p,
        ]
        function.restype = ctypes.c_int32
    if add(backend.SYSTEM_OBJECT, ctypes.byref(prop), listener, None):
        raise RuntimeError("process listener unavailable")

    removal = ["pending"]

    def close():
        alive[0] = False
        if removal[0] == "removed":
            return
        if removal[0] == "failed":
            raise RuntimeError("process listener cleanup unavailable")
        try:
            if remove(backend.SYSTEM_OBJECT, ctypes.byref(prop), listener, None):
                raise RuntimeError("process listener cleanup unavailable")
        except Exception:
            removal[0] = "failed"
            _RETAINED_FAILED_LISTENERS.append((listener, prop))
            raise
        removal[0] = "removed"

    return close


def translate_process_pid(backend, pid: int) -> int | None:
    """Return the AudioObjectID for a process by PID, or None if not found."""
    prop = backend.AudioObjectPropertyAddress(
        backend.PROP_TRANSLATE_PID_TO_PROCESS,
        backend.SCOPE_GLOBAL,
        backend.ELEMENT_MAIN,
    )
    size = ctypes.c_uint32(4)
    result = ctypes.c_uint32(0)
    qualifier_pid = ctypes.c_int32(pid)
    status = backend._ca.AudioObjectGetPropertyData(
        backend.SYSTEM_OBJECT,
        ctypes.byref(prop),
        4,
        ctypes.byref(qualifier_pid),
        ctypes.byref(size),
        ctypes.byref(result),
    )
    if status != 0 or result.value == 0:
        return None
    return result.value
