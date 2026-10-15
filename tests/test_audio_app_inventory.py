"""Complete, exact-identity inventory and non-querying observer regressions."""

import ctypes
from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import (
    MAX_APP_OBSERVATIONS,
    AppObservation,
    AudioAppInventory,
    subscribe_process_list,
    subscribe_workspace,
)
from scarecrow.tap_routing_binding import (
    RoutingBindingUnavailableError,
    observed_inventory,
    strict_process_observations,
)


class ProcessAPI:
    PROP_PROCESS_IS_RUNNING_OUTPUT = 1

    def get_audio_process_list(self, **_kwargs):
        return [1, 2, 3]

    def get_audio_process_pid(self, process):
        return process + 100

    def get_audio_process_bundle_identity(self, process):
        return {1: "com.app", 2: "com.app.helper", 3: None}[process]

    def get_uint32_property(self, process, _selector):
        return {1: True, 2: None, 3: False}[process]


def test_exact_helpers_and_unattributed_rows_never_guess_app_families():
    api = ProcessAPI()
    inventory = AudioAppInventory(lambda: strict_process_observations(api))
    snapshot = inventory.refresh()
    assert [a["bundle_id"] for a in snapshot["apps"]] == ["com.app", "com.app.helper"]
    assert snapshot["apps"][1]["output_active"] is None
    assert snapshot["diagnostics"] == [
        {
            "bundle_id": None,
            "pid": 103,
            "running": True,
            "output_active": False,
            "selectable": False,
            "reason": "unattributed audio process",
        }
    ]
    api.get_audio_process_list = lambda **kw: [2]
    assert inventory.refresh()["apps"][0]["bundle_id"] == "com.app.helper"
    assert inventory.snapshot(expected_revision=0)["availability"] == "stale"


@pytest.mark.parametrize(
    "problem", ["identity", "pid", "partial", "capacity", "duplicate"]
)
def test_complete_observation_failure_cannot_leave_eligible_cache(problem):
    api = ProcessAPI()
    inventory = AudioAppInventory(lambda: strict_process_observations(api))
    assert inventory.refresh()["availability"] == "available"
    if problem == "identity":

        def failure(_process):
            raise RuntimeError("unreadable identity")

        api.get_audio_process_bundle_identity = failure
    elif problem == "pid":
        api.get_audio_process_pid = lambda _process: None
    elif problem == "capacity":
        api.get_audio_process_list = lambda **kw: list(range(MAX_APP_OBSERVATIONS + 1))
    elif problem == "duplicate":
        api.get_audio_process_pid = lambda _: 101
    else:

        def partial(**kw):
            raise RuntimeError("partial provider")

        api.get_audio_process_list = partial
    assert inventory.refresh()["availability"] == "unavailable"
    with pytest.raises(RoutingBindingUnavailableError):
        strict_process_observations(api)


def test_callbacks_only_invalidate_request_refresh_and_retained_cleanup_is_inert():
    callbacks, queried, requests = [], [], []

    def subscribe(callback):
        callbacks.append(callback)

        def failed_remove():
            raise RuntimeError("retained subscription")

        return failed_remove

    inventory = observed_inventory(
        provider=lambda: queried.append(True) or [AppObservation("com.app", 111)],
        process_subscribe=subscribe,
        workspace_subscribe=subscribe,
        on_change=lambda: requests.append(True),
    )
    inventory.start(refresh=False)
    for callback in callbacks:
        callback()
    assert not queried and len(requests) == 2
    assert inventory.refresh()["availability"] == "available"
    inventory.close()
    snapshot = inventory.snapshot()
    for callback in callbacks:
        callback()
    assert inventory.snapshot() == snapshot
    assert snapshot["availability"] == "unavailable"


def test_self_bundle_and_pid_remain_unselectable_after_refresh():
    rows = [AppObservation("com.self", 77)]
    inventory = AudioAppInventory(lambda: rows, self_pids={77})
    inventory.refresh()
    rows[:] = [AppObservation("com.self", 78), AppObservation("com.other", 77)]
    assert all(not app["selectable"] for app in inventory.refresh()["apps"])


def test_workspace_retains_two_tokens_and_retained_callbacks_are_inert():
    callbacks, removed, requests = [], [], []

    class Center:
        def addObserverForName_object_queue_usingBlock_(  # noqa: N802
            self, name, obj, queue, callback
        ):
            callbacks.append(callback)
            return name

        def removeObserver_(self, token):  # noqa: N802
            removed.append(token)

    close = subscribe_workspace(
        lambda: requests.append(True),
        SimpleNamespace(notificationCenter=lambda: Center()),
    )
    callbacks[0](None)
    close()
    callbacks[1](None)
    assert len(requests) == 1 and len(removed) == 2


@pytest.mark.parametrize("remove_status", [0, 1])
def test_hal_listener_cleanup_is_idempotent_or_honestly_retained(remove_status):
    from scarecrow.audio_app_inventory import _RETAINED_FAILED_LISTENERS

    class Address(ctypes.Structure):
        _fields_ = [
            ("selector", ctypes.c_uint32),
            ("scope", ctypes.c_uint32),
            ("element", ctypes.c_uint32),
        ]

    class Function:
        def __init__(self, result):
            self.result = result
            self.calls = 0

        def __call__(self, _object, _prop, callback, _context):
            self.callback = callback
            self.calls += 1
            return self.result

    add, remove, requests = Function(0), Function(remove_status), []
    backend = SimpleNamespace(
        AudioObjectPropertyAddress=Address,
        SYSTEM_OBJECT=1,
        PROP_PROCESS_OBJECT_LIST=2,
        SCOPE_GLOBAL=3,
        ELEMENT_MAIN=0,
        _ca=SimpleNamespace(
            AudioObjectAddPropertyListener=add, AudioObjectRemovePropertyListener=remove
        ),
    )
    count = len(_RETAINED_FAILED_LISTENERS)
    close = subscribe_process_list(lambda: requests.append(True), backend)
    add.callback(1, 0, None, None)
    for _ in range(2):
        if remove_status:
            with pytest.raises(RuntimeError):
                close()
        else:
            close()
    add.callback(1, 0, None, None)
    assert len(requests) == 1 and remove.calls == 1
    assert len(_RETAINED_FAILED_LISTENERS) == count + remove_status


@pytest.mark.parametrize("identity", ["", "bad identity", "a" * 256, "app.\x00control"])
def test_unsupported_identity_is_diagnostic_without_disabling_valid_apps(identity):
    api = ProcessAPI()
    original = api.get_audio_process_bundle_identity
    api.get_audio_process_bundle_identity = lambda process: (
        identity if process == 2 else original(process)
    )
    inventory = AudioAppInventory(lambda: strict_process_observations(api))
    snapshot = inventory.refresh()
    assert snapshot["availability"] == "available"
    assert [row["bundle_id"] for row in snapshot["apps"]] == ["com.app"]
    row = next(row for row in snapshot["diagnostics"] if row["pid"] == 102)
    assert row["bundle_id"] is None and row["selectable"] is False
    assert row["reason"] == "unsupported audio process bundle identity"


@pytest.mark.parametrize(
    "version,expected",
    [((27, 0, 1), True), ((26, 0, 1), True), ((15, 7, 0), False)],
)
def test_native_os_version_is_lazy_and_uses_process_info_not_compatibility(
    monkeypatch, version, expected
):
    import sys

    from scarecrow.tap_routing_binding import LazyCoreAudioTapAPI, native_macos_version

    calls = []

    def process_info():
        calls.append(True)
        return SimpleNamespace(operatingSystemVersion=lambda: version)

    monkeypatch.setitem(
        sys.modules,
        "Foundation",
        SimpleNamespace(NSProcessInfo=SimpleNamespace(processInfo=process_info)),
    )
    api = LazyCoreAudioTapAPI()
    assert not calls
    assert native_macos_version() == version
    assert api.supports_bundle_routing() is expected
    assert len(calls) == 2


def test_previously_observed_external_self_pid_retires_after_complete_disappearance(
    monkeypatch,
):
    monkeypatch.setattr("scarecrow.audio_app_inventory.os.getpid", lambda: 77)
    rows = [AppObservation("com.self.helper", 88)]
    inventory = AudioAppInventory(lambda: rows, self_pids={88})
    assert inventory.refresh()["apps"][0]["selectable"] is False
    rows.clear()
    assert inventory.refresh()["availability"] == "available"
    rows[:] = [
        AppObservation("com.foreign", 88),
        AppObservation("com.self.helper", 89),
        AppObservation("com.own", 77),
    ]
    snapshot = inventory.refresh()
    selectable = {row["bundle_id"]: row["selectable"] for row in snapshot["apps"]}
    assert selectable == {
        "com.foreign": True,
        "com.self.helper": False,
        "com.own": False,
    }
    assert 88 not in inventory._self_pids and 77 in inventory._self_pids


def test_failed_observation_does_not_retire_previously_observed_self_pid():
    inventory = AudioAppInventory(
        lambda: [AppObservation("com.self.helper", 88)], self_pids={88}
    )
    inventory.refresh()
    inventory._provider = lambda: (_ for _ in ()).throw(RuntimeError("incomplete"))
    assert inventory.refresh()["availability"] == "unavailable"
    assert 88 in inventory._self_pids


def test_workspace_callback_suppresses_benign_refresh_request_failure():
    callbacks = []

    def failed():
        raise RuntimeError("benign request failure")

    class Center:
        def addObserverForName_object_queue_usingBlock_(  # noqa: N802
            self, name, obj, queue, callback
        ):
            callbacks.append(callback)
            return name

        def removeObserver_(self, token):  # noqa: N802
            pass

    close = subscribe_workspace(failed, SimpleNamespace(notificationCenter=Center))
    callbacks[0](None)
    close()
    callbacks[1](None)


@pytest.mark.parametrize(
    "version",
    [
        (26, 0),
        (26, 0, 1, 2),
        (True, 0, 1),
        (26, -1, 0),
        (26, 0.0, 1),
        ("26", 0, 1),
        None,
    ],
)
def test_native_os_version_rejects_invalid_tuple_components_and_arity(
    monkeypatch, version
):
    import sys

    from scarecrow.tap_routing_binding import native_macos_version

    monkeypatch.setitem(
        sys.modules,
        "Foundation",
        SimpleNamespace(
            NSProcessInfo=SimpleNamespace(
                processInfo=lambda: SimpleNamespace(
                    operatingSystemVersion=lambda: version
                )
            )
        ),
    )
    assert native_macos_version() is None
