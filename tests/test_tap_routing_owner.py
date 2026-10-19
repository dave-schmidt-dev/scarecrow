"""Real owner admission and binding functions, with every framework symbol injected."""

import copy
import ctypes
import importlib.util
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.tap_routing_binding import (
    CATapRoutingBinding,
    ExistingTapBinding,
    LazyCoreAudioTapAPI,
    RoutingBindingUnavailableError,
    observed_inventory,
    strict_process_observations,
)
from tests._native_runtime_support import command

SELF = "com.zerodelta.scarecrow.mac"
HELPER = "com.zerodelta.scarecrow.helper"
APP = "com.example.app"
STOPPED = "com.example.stopped"


class Description:
    selectors = (
        ("name", "setName_", "name"),
        ("UUID", "setUUID_", "UUID"),
        ("processes", "setProcesses_", "processes"),
        ("bundleIDs", "setBundleIDs_", "bundles"),
        ("isMono", "setMono_", "mono"),
        ("isExclusive", "setExclusive_", "exclusive"),
        ("isMixdown", "setMixdown_", "mixdown"),
        ("isPrivate", "setPrivate_", "private"),
        ("isProcessRestoreEnabled", "setProcessRestoreEnabled_", "restore"),
        ("isMuted", "setMuteBehavior_", "mute"),
        ("deviceUID", "setDeviceUID_", "device"),
        ("stream", "setStream_", "stream"),
    )

    def __init__(self):
        self.fields = dict(
            name="fixture-name",
            UUID="fixture-tap",
            processes=(),
            bundles=(),
            exclusive=True,
            restore=True,
            mute=0,
            private=True,
            mixdown=True,
            mono=False,
            device="keep-device",
            stream=7,
            unknown={"future": [1, 2]},
        )

    @classmethod
    def alloc(cls):
        return cls()

    def initStereoGlobalTapButExcludeProcesses_(self, values):  # noqa: N802
        return self

    def __getattr__(self, selector):
        for getter, setter, field in self.selectors:
            if selector == getter:
                return lambda: self.fields[field]
            if selector == setter:
                return lambda value: self.fields.__setitem__(
                    field, tuple(value) if field in ("bundles", "processes") else value
                )
        raise AttributeError(selector)


class API:
    def __init__(self):
        self.description = Description()
        self.calls = []
        self.on_read = lambda: None
        self.on_set = lambda: None

    def read_description(self, tap):
        self.calls.append(("read", tap))
        self.on_read()
        return self.description

    def set_description(self, tap, description):
        self.calls.append(("set", tap))
        self.description = description
        self.on_set()


@pytest.fixture
def rig(tmp_path):
    api = API()
    inventory = AudioAppInventory(
        lambda: [AppObservation(APP, 111)], self_bundle_ids={HELPER}
    )
    inventory.refresh()
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=inventory,
        routing_binding=CATapRoutingBinding(api, fixture_only=True),
    )
    runtime = RuntimeCoordinator(capture=owner)
    handle = SimpleNamespace(tap_id=31, tap_uuid="fixture-tap", aggregate_id=71)
    owner._recording, owner._capture_generation = True, 12
    owner._session = SimpleNamespace(append_event=lambda _event: None)
    owner._aec_capture = SimpleNamespace(_handle=handle)
    owner._tap_routing.bind_existing(
        handle, lambda: getattr(owner._aec_capture, "_handle", None) is handle
    )
    yield SimpleNamespace(
        api=api, inventory=inventory, owner=owner, runtime=runtime, handle=handle
    )
    owner._recording, owner._session, owner._aec_capture = False, None, None
    owner.close_capture_controls()
    runtime.shutdown()


def update(rig, mode="include", bundles=(APP, STOPPED), revision=0):
    return rig.runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={
                "routing_mode": mode,
                "include_bundle_ids": list(bundles),
                "exclude_bundle_ids": [APP],
            },
            expected_revision=revision,
            routing_details_version=1,
        )
    )


@pytest.mark.parametrize(
    "mode,bundles,exclusive",
    [
        ("include", (APP, STOPPED), False),
        ("exclude", tuple(sorted((SELF, HELPER, APP))), True),
        ("all", tuple(sorted((SELF, HELPER))), True),
        ("include", (), False),
    ],
)
def test_owner_command_uses_same_tap_copy_and_retains_unavailable(
    rig, mode, bundles, exclusive
):
    def unlocked_read():
        assert not rig.owner._controls_lock._is_owned()

    rig.api.on_read = unlocked_read
    original = rig.api.description
    original_fields = copy.deepcopy(original.fields)
    response = update(rig, mode, () if not bundles else (APP, STOPPED))
    assert response.ok
    routing = response.payload["routing"]
    assert routing["state"] == "unsupported" and routing["applied"] is None
    assert routing["timing"]["availability"] == "unavailable"
    binding = routing["binding"]
    assert binding["state"] == "verified"
    assert binding["evidence_kind"] == "injected-hal-fixture"
    assert binding["bundle_ids"] == list(bundles)
    assert binding["exclusive"] is exclusive
    assert rig.api.calls == [("read", 31), ("set", 31), ("read", 31)]
    assert rig.api.description is not original
    assert original.fields == original_fields
    for field in ("UUID", "private", "mixdown", "mono", "device", "stream", "unknown"):
        assert rig.api.description.fields[field] == original_fields[field]
    assert rig.owner._aec_capture._handle is rig.handle
    assert rig.owner.current_operation_token is None
    assert rig.runtime.lifecycle.active is None


def test_production_default_does_not_load_framework_or_promote_fixture(
    tmp_path, monkeypatch
):
    def forbidden(*_args):
        pytest.fail("host loader called")

    monkeypatch.setattr(ctypes.cdll, "LoadLibrary", forbidden)
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "p.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    try:
        response = runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"routing_mode": "include"},
                expected_revision=0,
                routing_details_version=1,
            )
        )
        # REAL-ROUTE M0b: the closed production gate refuses an inapplicable filter.
        assert not response.ok and "app filtering is unavailable" in response.error
    finally:
        owner.close_capture_controls()
        runtime.shutdown()


@pytest.mark.parametrize(
    "change", ["uuid", "restore", "mute", "bundles", "private", "exception"]
)
def test_failed_readback_preserves_desired_and_never_applied(rig, change):
    reads = [0]

    def changed_read():
        reads[0] += 1
        if reads[0] == 2:
            if change == "exception":
                raise RuntimeError("injected property failure")
            field, value = {
                "uuid": ("UUID", "other"),
                "restore": ("restore", False),
                "mute": ("mute", 1),
                "bundles": ("bundles", ()),
                "private": ("private", False),
            }[change]
            rig.api.description.fields[field] = value

    rig.api.on_read = changed_read
    response = update(rig)
    assert response.ok  # Persistence succeeded; binding did not.
    assert response.payload["preferences"]["include_bundle_ids"] == [APP, STOPPED]
    assert response.payload["routing"]["binding"]["state"] == "unavailable"
    assert response.payload["routing"]["applied"] is None
    assert (
        rig.runtime.dispatch(command("capture_snapshot")).payload["routing"]["applied"]
        is None
    )


@pytest.mark.parametrize("stage", ["initial_read", "setter", "readback"])
@pytest.mark.parametrize(
    "fence",
    ["expire", "deadline", "resource", "session", "generation", "inventory", "close"],
)
def test_owner_fences_every_binding_boundary(rig, stage, fence):
    def invalidate():
        if fence == "expire":
            rig.runtime.lifecycle.expire(
                rig.runtime.lifecycle.active.token.operation_id
            )
        elif fence == "deadline":
            deadline = rig.runtime.lifecycle.active.token.deadline
            rig.owner._monotonic = lambda: deadline + 1
        elif fence == "resource":
            rig.owner._aec_capture._handle = object()
        elif fence == "session":
            rig.owner._session = object()
        elif fence == "generation":
            rig.owner._capture_generation += 1
        elif fence == "inventory":
            rig.inventory.invalidate()
        else:
            rig.owner._tap_routing.close()

    reads = [0]

    def on_read():
        reads[0] += 1
        if (stage == "initial_read" and reads[0] == 1) or (
            stage == "readback" and reads[0] == 2
        ):
            invalidate()

    rig.api.on_read = on_read
    rig.api.on_set = invalidate if stage == "setter" else lambda: None
    response = update(rig)
    assert (
        response.payload is None
        or response.payload.get("routing", {}).get("applied") is None
    )
    assert rig.owner._tap_routing.diagnostic()["state"] == "unavailable"
    assert len(rig.api.calls) == {"initial_read": 1, "setter": 2, "readback": 3}[stage]


def test_observers_invalidate_without_query_then_owner_admission_coalesces(rig):
    callbacks, cleanup, providers = [], [], []

    def subscribe(callback):
        callbacks.append(callback)
        return lambda: cleanup.append(True)

    def provider():
        providers.append(True)
        return strict_process_observations(ProcessAPI())

    rig.inventory.close()
    inventory = observed_inventory(
        provider=provider,
        process_subscribe=subscribe,
        workspace_subscribe=subscribe,
        on_change=rig.owner._tap_routing.request_refresh,
        self_bundle_ids={HELPER},
    )
    rig.owner._app_inventory = inventory
    inventory.start(refresh=False)
    for callback in callbacks:
        callback()
        callback()
    assert providers == [] and rig.api.calls == []
    rig.owner._tap_routing.flush_requested()
    pending = rig.owner._tap_routing._pending
    assert pending.wait(2).ok
    assert len(providers) == 1
    assert len(rig.api.calls) == 3
    rig.owner._tap_routing.flush_requested()
    assert len(providers) == 1
    inventory.close()
    snapshot = inventory.snapshot()
    for callback in callbacks:
        callback()
    assert inventory.snapshot() == snapshot
    assert cleanup == [True, True]
    assert len(providers) == 1


class ProcessAPI:
    PROP_PROCESS_IS_RUNNING_OUTPUT = 17

    def get_audio_process_list(self, *, require_complete):
        assert require_complete
        return [1, 2]

    def get_audio_process_pid(self, process):
        return 100 + process

    def get_audio_process_bundle_id(self, process):
        return f"com.app.{process}"

    def get_uint32_property(self, process, selector):
        assert selector == 17
        return None if process == 1 else 0


def test_strict_process_identity_distinguishes_empty_failure_and_unknown_output():
    api = ProcessAPI()
    rows = strict_process_observations(api)
    assert rows[0].output_active is None
    assert rows[1].output_active is False
    api.get_audio_process_list = lambda **_kw: []
    assert strict_process_observations(api) == []

    def failed(**_kw):
        raise RuntimeError("property unavailable")

    api.get_audio_process_list = failed
    with pytest.raises(RoutingBindingUnavailableError):
        strict_process_observations(api)


@pytest.mark.parametrize(
    "field,value",
    [("tap_id", 0), ("tap_id", True), ("aggregate_id", None), ("tap_uuid", "")],
)
def test_borrowed_identity_rejects_unknown_without_resource_calls(field, value):
    handle = SimpleNamespace(tap_id=31, tap_uuid="fixture-tap", aggregate_id=71)
    setattr(handle, field, value)
    with pytest.raises(RoutingBindingUnavailableError):
        ExistingTapBinding.from_handle(handle)


def test_native_low_level_functions_use_only_tdsc_with_fake_library(monkeypatch):
    # Replace library loader BEFORE evaluating the actual _coreaudio module.
    class Function:
        def __init__(self, callback=lambda *_args: 0):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class Library:
        def __init__(self):
            self.functions = {}

        def __getattr__(self, name):
            return self.functions.setdefault(name, Function())

    ca, cf = Library(), Library()
    monkeypatch.setattr(ctypes.c_void_p, "in_dll", lambda *_args: ctypes.c_void_p())
    monkeypatch.setattr(ctypes.util, "find_library", lambda name: name)
    monkeypatch.setattr(
        ctypes.cdll, "LoadLibrary", lambda name: ca if name == "CoreAudio" else cf
    )
    spec = importlib.util.spec_from_file_location(
        "injected_coreaudio", Path(__file__).parents[1] / "scarecrow/_coreaudio.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    calls = []

    def get_data(object_id, prop, _qual_size, _qual, size, data):
        address = prop._obj
        calls.append(("get", object_id, address.mSelector, size._obj.value))
        data._obj.value = 12345
        return 0

    def set_data(object_id, prop, _qual_size, _qual, size, data):
        calls.append(("set", object_id, prop._obj.mSelector, size, data._obj.value))
        return 0

    ca.functions["AudioObjectGetPropertyData"].callback = get_data
    ca.functions["AudioObjectSetPropertyData"].callback = set_data
    assert module.get_tap_description_pointer(31) == 12345
    module.set_tap_description_pointer(31, 12345)
    assert [item[:3] for item in calls] == [
        ("get", 31, int.from_bytes(b"tdsc", "big")),
        ("set", 31, int.from_bytes(b"tdsc", "big")),
    ]
    assert calls[0][3] == calls[1][3] == ctypes.sizeof(ctypes.c_void_p())
    ca.functions["AudioObjectGetPropertyDataSize"].callback = lambda *_args: 1
    assert module.get_audio_process_list() == []
    with pytest.raises(RuntimeError):
        module.get_audio_process_list(require_complete=True)
    ca.functions["AudioObjectSetPropertyData"].callback = lambda *_args: 1
    with pytest.raises(RuntimeError):
        module.set_tap_description_pointer(31, 12345)

    def size_value(value):
        def callback(_id, _prop, _qual_size, _qual, out_size):
            out_size._obj.value = value
            return 0

        return callback

    for invalid_size in (1, 513 * ctypes.sizeof(ctypes.c_uint32)):
        ca.functions["AudioObjectGetPropertyDataSize"].callback = size_value(
            invalid_size
        )
        with pytest.raises(RuntimeError):
            module.get_audio_process_list(require_complete=True)
    ca.functions["AudioObjectGetPropertyDataSize"].callback = size_value(0)
    ca.functions["AudioObjectGetPropertyData"].callback = lambda *_args: 0
    assert module.get_audio_process_list(require_complete=True) == []
    ca.functions["AudioObjectGetPropertyData"].callback = lambda *_args: 1
    with pytest.raises(RuntimeError):
        module.get_audio_process_list(require_complete=True)


def test_lazy_native_api_uses_injected_objc_and_property_symbols(monkeypatch):
    calls = []
    description = Description()
    fake = SimpleNamespace(
        get_tap_description_pointer=lambda tap: calls.append(("get", tap)) or 12,
        set_tap_description_pointer=lambda tap, ptr: calls.append(("set", tap, ptr)),
        cfrelease=lambda ptr: calls.append(("release", ptr)),
    )
    import scarecrow

    monkeypatch.setattr(scarecrow, "_coreaudio", fake, raising=False)
    monkeypatch.setitem(sys.modules, "scarecrow._coreaudio", fake)
    monkeypatch.setitem(
        sys.modules,
        "objc",
        SimpleNamespace(
            objc_object=lambda **kw: description if kw == {"c_void_p": 12} else None,
            pyobjc_id=lambda obj: 12 if obj is description else None,
        ),
    )
    api = LazyCoreAudioTapAPI()
    assert api.read_description(31).fields == description.fields
    api.set_description(31, description)
    assert calls == [("get", 31), ("release", 12), ("set", 31, 12)]


@pytest.mark.parametrize("change", ["inventory", "recording", "session", "resource"])
def test_previous_fixture_diagnostic_reconciles_after_source_change(rig, change):
    assert update(rig).payload["routing"]["binding"]["state"] == "verified"
    if change == "inventory":
        rig.inventory.invalidate()
    elif change == "recording":
        rig.owner._recording = False
    elif change == "session":
        rig.owner._session = object()
    else:
        rig.owner._aec_capture._handle = object()
    request = command("capture_snapshot", routing_details_version=1)
    response = rig.runtime.dispatch(request)
    assert response.ok
    assert response.payload["routing"]["binding"]["state"] == "unavailable"
    assert response.payload["routing"]["applied"] is None


def test_late_expired_setter_never_verifies_or_overlaps_new_configuration(rig):
    entered, release = Event(), Event()

    def held():
        entered.set()
        assert release.wait(2)

    rig.api.on_set = held
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(update, rig)
        try:
            assert entered.wait(2)
            operation = rig.runtime.lifecycle.active.token.operation_id
            assert rig.runtime.lifecycle.expire(operation)
            assert (
                rig.owner._tap_routing.reconcile(
                    None, rig.owner._preferences_store.snapshot()
                )["state"]
                == "unavailable"
            )
            assert len(rig.api.calls) == 2
        finally:
            release.set()
        assert not pending.result(2).ok
    assert len(rig.api.calls) == 2
    assert rig.owner._tap_routing.diagnostic()["state"] == "unavailable"
    rig.api.on_set = lambda: None
    assert (
        update(rig, mode="exclude", revision=1).payload["routing"]["binding"]["state"]
        == "verified"
    )


def test_busy_admission_keeps_observation_pending_for_next_poll(rig, monkeypatch):
    controller = rig.owner._tap_routing
    controller.request_refresh()
    real_dispatch = rig.runtime.dispatch_capture_operation

    class BusyHandle:
        done = True

    def busy(*_args, **kwargs):
        kwargs["on_complete"](SimpleNamespace(ok=False, error_code="busy"))
        return BusyHandle()

    monkeypatch.setattr(rig.runtime, "dispatch_capture_operation", busy)
    controller.flush_requested()
    assert controller._consumed < controller._requested
    monkeypatch.setattr(rig.runtime, "dispatch_capture_operation", real_dispatch)
    controller.flush_requested()
    assert controller._pending.wait(2).ok
    assert len(rig.api.calls) == 3
    assert controller._consumed == controller._requested


@pytest.mark.parametrize("problem", ["duplicate", "invalid_object", "missing_identity"])
def test_strict_incomplete_process_observation_has_no_snapshot_fallback(problem):
    api = ProcessAPI()
    if problem == "duplicate":
        api.get_audio_process_pid = lambda _process: 101
    elif problem == "invalid_object":
        api.get_audio_process_list = lambda **_kw: [True]
    else:
        api.get_audio_process_bundle_id = lambda _process: None
    with pytest.raises(RoutingBindingUnavailableError):
        strict_process_observations(api)


def test_fixture_flag_cannot_enable_default_real_framework_bindings(rig, monkeypatch):
    def forbidden(*_args):
        pytest.fail("unqualified native loader or property call")

    monkeypatch.setattr(ctypes.cdll, "LoadLibrary", forbidden)
    routing, prefs = rig.owner._tap_routing, rig.owner._preferences_store
    for api in (None, LazyCoreAudioTapAPI()):
        adapter = CATapRoutingBinding(api, fixture_only=True)
        assert adapter.fixture_only is False
        routing.adapter = adapter
        response = update(rig, revision=prefs.snapshot().revision)
        assert response.ok and response.payload["routing"]["applied"] is None
        assert response.payload["routing"]["binding"]["state"] == "unavailable"
        routing.request_refresh()
        routing.flush_requested()
        if routing._pending is not None:
            assert routing._pending.wait(2).ok
    assert rig.api.calls == []


class SyntheticTapAPI(API):
    """Declared synthetic adapter, never eligible to mint native receipts."""

    def supports_bundle_routing(self):
        return True

    def aggregate_tap_uuids(self, _aggregate):
        return ("fixture-tap",)

    def aggregate_composition(self, _aggregate):
        return {
            "uid": "aggregate-uid",
            "master": "mic-uid",
            "subdevices": ({"uid": "mic-uid"},),
            "taps": ({"uid": "fixture-tap"},),
        }


def production_case():
    """Exercise the production algorithm with declared synthetic diagnostics."""
    from scarecrow.routing_activation import BindingReceipt

    api = fake = SyntheticTapAPI()
    binding = ExistingTapBinding.from_handle(
        SimpleNamespace(
            tap_id=31,
            tap_uuid="fixture-tap",
            aggregate_id=71,
            aggregate_uid="aggregate-uid",
            mic_uid="mic-uid",
        )
    )
    desired = SimpleNamespace(
        bundle_ids=(APP,),
        exclusive=False,
        preferences_revision=1,
        inventory_revision=2,
        inventory_generation=3,
        operation_generation=4,
    )
    expected = BindingReceipt(
        "a" * 40,
        31,
        "fixture-tap",
        71,
        1,
        2,
        3,
        5,
        True,
        operation_id="command-1",
        operation_generation=4,
    )
    return CATapRoutingBinding(api), fake, binding, desired, expected


def test_synthetic_adapter_verifies_without_native_receipt_or_applied_claim():
    adapter, fake, binding, desired, expected = production_case()
    result = adapter.verify_production(
        binding, desired, lambda: True, expected=expected
    )
    assert fake.calls == [("read", 31), ("set", 31), ("read", 31)]
    assert result["receipt"] is None
    assert result["evidence_kind"] == "synthetic-catap-readback"


@pytest.mark.parametrize(
    "stage",
    [
        "read",
        "copy",
        "set",
        "readback",
        "publication",
        "uuid",
        "membership",
        "topology",
        "context",
        "os",
    ],
)
def test_production_failures_never_mint_receipt_or_create_graph(monkeypatch, stage):
    from dataclasses import replace

    adapter, fake, binding, desired, expected = production_case()
    valid = [True]
    if stage == "copy":
        monkeypatch.setattr(
            Description, "alloc", classmethod(lambda cls: fake.description)
        )
    elif stage == "read":
        fake.on_read = lambda: (_ for _ in ()).throw(RuntimeError("failed read"))
    elif stage == "set":
        fake.on_set = lambda: (_ for _ in ()).throw(RuntimeError("failed set"))
    elif stage in ("readback", "publication"):
        reads = [0]

        def changed():
            reads[0] += 1
            if reads[0] == 2:
                if stage == "readback":
                    fake.description.fields["restore"] = False
                else:
                    valid[0] = False

        fake.on_read = changed
    elif stage == "uuid":
        fake.description.fields["UUID"] = "reused-object-id"
    elif stage == "membership":
        adapter.api.aggregate_tap_uuids = lambda _id: ("other-tap",)
    elif stage == "topology":
        adapter.api.aggregate_composition = lambda _id: {}
    elif stage == "context":
        expected = replace(expected, operation_generation=99)
    else:
        adapter.api.supports_bundle_routing = lambda: False
    with pytest.raises(RoutingBindingUnavailableError):
        adapter.verify_production(binding, desired, lambda: valid[0], expected=expected)
    assert all(call[0] in ("read", "set") for call in fake.calls)


def test_production_all_policy_restores_legacy_empty_exclusion_list(monkeypatch):
    adapter, fake, binding, desired, expected = production_case()
    desired.bundle_ids, desired.exclusive = (), True
    result = adapter.verify_production(
        binding, desired, lambda: True, expected=expected
    )
    assert result["bundle_ids"] == [] and result["exclusive"] is True
    assert fake.description.processes() == ()
    assert result["process_restore_enabled"] is True  # policy, not acoustic proof


def test_lazy_api_releases_hal_description_even_if_clone_fails(monkeypatch):
    import scarecrow

    releases = []
    fake = SimpleNamespace(
        get_tap_description_pointer=lambda _tap: 99, cfrelease=releases.append
    )
    monkeypatch.setattr(scarecrow, "_coreaudio", fake)
    monkeypatch.setitem(
        sys.modules,
        "objc",
        SimpleNamespace(objc_object=lambda **kw: Description()),
    )
    monkeypatch.setattr(
        Description,
        "alloc",
        classmethod(lambda cls: (_ for _ in ()).throw(ValueError())),
    )
    with pytest.raises(ValueError):
        LazyCoreAudioTapAPI().read_description(31)
    assert releases == [99]


@pytest.mark.parametrize("failure", [None, "getter", "setter", "alias"])
def test_clone_preserves_fields_and_original_on_failure(monkeypatch, failure):
    from scarecrow.tap_routing_binding import clone_tap_description

    original = Description()
    original.fields.update(
        processes=[11, 22],
        bundles=[APP, STOPPED],
        mono=True,
        private=False,
        mixdown=False,
        restore=False,
        mute=2,
    )
    before = copy.deepcopy(original.fields)
    if failure == "getter":
        original.stream = lambda: (_ for _ in ()).throw(ValueError())
    elif failure == "setter":
        broken = Description()
        broken.setStream_ = lambda value: (_ for _ in ()).throw(ValueError())
        monkeypatch.setattr(Description, "alloc", classmethod(lambda cls: broken))
    elif failure == "alias":
        monkeypatch.setattr(Description, "alloc", classmethod(lambda cls: original))
    if failure:
        with pytest.raises((ValueError, RoutingBindingUnavailableError)):
            clone_tap_description(original)
    else:
        cloned = clone_tap_description(original)
        assert cloned is not original
        for getter, _setter, _field in Description.selectors:
            old, new = getattr(original, getter)(), getattr(cloned, getter)()
            if getter in ("processes", "bundleIDs"):
                assert tuple(old) == tuple(new)
            else:
                assert old == new
        original.fields["processes"].append(33)
        assert tuple(cloned.processes()) == (11, 22)
        original.fields["processes"].pop()
    assert original.fields == before


def test_real_owned_catap_description_clone_without_hal():
    import CoreAudio

    from scarecrow.tap_routing_binding import clone_tap_description

    kind = CoreAudio.CATapDescription
    original = kind.alloc().initStereoGlobalTapButExcludeProcesses_([11, 22])
    original.setName_("synthetic owned clone")
    original.setBundleIDs_([APP, STOPPED])
    original.setProcessRestoreEnabled_(True)
    original.setMuteBehavior_(2)
    original.setPrivate_(True)
    original.setDeviceUID_("synthetic-device")
    original.setStream_(7)
    cloned = clone_tap_description(original)
    assert cloned is not original
    for getter, _setter, _field in Description.selectors:
        assert getattr(cloned, getter)() == getattr(original, getter)()
    cloned.setProcesses_([33])
    assert tuple(original.processes()) == (11, 22)
