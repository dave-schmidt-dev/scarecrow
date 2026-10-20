"""REAL-ROUTE M2: the same-tap qualification producer.

Exercised with a strict fake API, so no HAL read ever happens. The executor
wiring and route clearing live in ``test_tap_route_clearing.py``.
"""

from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from scarecrow import audio_tap, tap_route_qualification
from scarecrow.audio_tap import MicTapHandle
from scarecrow.routing_activation import BindingReceipt, binding_reason
from scarecrow.tap_route_qualification import (
    VerifiedDescription,
    candidate_id,
    qualify_same_tap,
)
from scarecrow.tap_routing_binding import LazyCoreAudioTapAPI
from tests.test_tap_routing_owner import Description

OPEN = SimpleNamespace(ROUTING_HOST_GATE_OPEN=True)
CLOSED = SimpleNamespace(ROUTING_HOST_GATE_OPEN=False)
BUILD = "scarecrow-test"
STALE = "f" * 40


def _handle(**overrides) -> MicTapHandle:
    values = {
        "tap_id": 31,
        "tap_uuid": "fixture-tap",
        "aggregate_id": 71,
        "aggregate_uid": "aggregate-uid",
        "aggregate_name": "Synthetic",
        "device_index": 3,
        "mic_uid": "mic-uid",
        "mic_channels": 1,
        "tap_channels": 1,
        "sample_rate": 48000.0,
    }
    values.update(overrides)
    return MicTapHandle(**values)


class FakeAPI:
    """Records every call; defaults describe a healthy, untouched owned tap."""

    def __init__(self):
        self.calls = []
        self.supported = True
        self.topology = {
            "uid": "aggregate-uid",
            "master": "mic-uid",
            "subdevices": ({"uid": "mic-uid"},),
            "taps": ({"uid": "fixture-tap"},),
        }
        self.description = Description()
        self.read_error = None

    def supports_bundle_routing(self):
        self.calls.append("supports")
        return self.supported

    def aggregate_composition(self, aggregate_id):
        self.calls.append(("composition", aggregate_id))
        return self.topology

    def read_description(self, tap_id):
        self.calls.append(("read", tap_id))
        if self.read_error is not None:
            raise self.read_error
        return self.description

    def set_description(self, tap_id, description):
        raise AssertionError("qualification must never write tdsc")

    def aggregate_tap_uuids(self, aggregate_id):
        raise AssertionError("qualification must not read membership separately")


@pytest.fixture
def native(monkeypatch):
    """Treat the fake as the declared native API and the handle as live."""
    handle = _handle()
    monkeypatch.setattr(
        tap_route_qualification, "_declared_native_api", lambda api: True
    )
    monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", handle)
    return handle


def _qualify(handle, api, *, generation=3, cfg=OPEN):
    return qualify_same_tap(
        handle, api, capture_generation=generation, build_id=BUILD, cfg=cfg
    )


# ---------------------------------------------------------------------------
# The producer
# ---------------------------------------------------------------------------


def test_qualifies_owned_untouched_tap(native):
    api = FakeAPI()
    result = _qualify(native, api)
    assert result is not None
    route, cid = result
    assert route == "same-tap"
    assert re.fullmatch(r"[0-9a-f]{40}", cid)
    assert cid == candidate_id(
        tap_uuid="fixture-tap",
        aggregate_uid="aggregate-uid",
        capture_generation=3,
        build_id=BUILD,
    )
    assert api.calls == ["supports", ("composition", 71), ("read", 31)]


def test_gate_closed_makes_zero_api_calls_and_skips_every_other_check(monkeypatch):
    """Gate closed: behaves as before this module, with no HAL read at all."""

    def boom(*_args, **_kwargs):
        raise AssertionError("gate closed must not reach any check")

    monkeypatch.setattr(tap_route_qualification, "_declared_native_api", boom)
    monkeypatch.setattr(tap_route_qualification, "_own_handle", boom)
    strict = SimpleNamespace(
        **{
            name: boom
            for name in (
                "supports_bundle_routing",
                "aggregate_composition",
                "read_description",
                "set_description",
                "aggregate_tap_uuids",
            )
        }
    )
    assert _qualify(_handle(), strict, cfg=CLOSED) is None
    assert _qualify(_handle(), strict, cfg=SimpleNamespace()) is None
    assert (
        _qualify(_handle(), strict, cfg=SimpleNamespace(ROUTING_HOST_GATE_OPEN=1))
        is None
    )


def test_gate_defaults_to_the_shipped_closed_config(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("shipped gate is closed")

    monkeypatch.setattr(tap_route_qualification, "_declared_native_api", boom)
    result = qualify_same_tap(
        _handle(), FakeAPI(), capture_generation=1, build_id=BUILD
    )
    assert result is None


@pytest.mark.parametrize("scope", ["instance", "class-subclass"])
def test_substituted_api_method_is_rejected_before_any_hal_read(monkeypatch, scope):
    handle = _handle()
    monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", handle)
    reads = []
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.read_existing_description_pointer",
        lambda *args, **kwargs: reads.append(args),
    )
    if scope == "instance":
        api = LazyCoreAudioTapAPI()
        api.supports_bundle_routing = lambda: True
        api.aggregate_composition = lambda _aggregate: FakeAPI().topology
        api.read_description = lambda _tap: Description()
    else:

        class Substitute(LazyCoreAudioTapAPI):
            def supports_bundle_routing(self):
                return True

        api = Substitute()
    assert _qualify(handle, api) is None
    assert reads == []


def test_pristine_native_api_reaches_the_os_check_then_stops_below_macos_26(
    monkeypatch,
):
    handle = _handle()
    monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", handle)
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.native_macos_version", lambda: (15, 6, 0)
    )
    reads = []
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.read_existing_description_pointer",
        lambda *args, **kwargs: reads.append(args),
    )
    assert _qualify(handle, LazyCoreAudioTapAPI()) is None
    assert reads == []


def test_macos_below_26_yields_none_without_topology_or_description_reads(native):
    api = FakeAPI()
    api.supported = False
    assert _qualify(native, api) is None
    assert api.calls == ["supports"]


def test_unknown_os_version_yields_none(monkeypatch):
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.native_macos_version", lambda: None
    )
    assert LazyCoreAudioTapAPI().supports_bundle_routing() is False


@pytest.mark.parametrize("kind", ["namespace", "subclass", "copy", "stale"])
def test_handle_must_be_the_live_micstaphandle_this_process_allocated(
    monkeypatch, kind
):
    live = _handle()
    monkeypatch.setattr(
        tap_route_qualification, "_declared_native_api", lambda api: True
    )
    monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", live)
    if kind == "namespace":
        handle = SimpleNamespace(
            **{field: getattr(live, field) for field in live.__dataclass_fields__}
        )
    elif kind == "subclass":

        class Forged(MicTapHandle):
            pass

        handle = Forged(**{f: getattr(live, f) for f in live.__dataclass_fields__})
        monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", handle)
    elif kind == "copy":
        handle = replace(live)
    else:
        monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", None)
        handle = live
    api = FakeAPI()
    assert _qualify(handle, api) is None
    assert api.calls == []


@pytest.mark.parametrize(
    "mutation",
    [
        {"taps": ({"uid": "fixture-tap"}, {"uid": "second-tap"})},
        {"taps": ({"uid": "foreign-tap"},)},
        {"taps": ()},
        {"master": "other-mic"},
        {"subdevices": ({"uid": "mic-uid"}, {"uid": "extra-mic"})},
        {"subdevices": ({"uid": "other-mic"},)},
        {"subdevices": ()},
        {"uid": "foreign-aggregate"},
    ],
    ids=[
        "two-taps",
        "foreign-tap-uuid",
        "no-tap",
        "wrong-master",
        "extra-subdevice",
        "wrong-subdevice",
        "no-subdevice",
        "foreign-aggregate",
    ],
)
def test_bad_topology_yields_none_before_the_description_read(native, mutation):
    api = FakeAPI()
    api.topology = {**api.topology, **mutation}
    assert _qualify(native, api) is None
    assert ("read", 31) not in api.calls


def test_non_mapping_topology_yields_none(native):
    api = FakeAPI()
    api.topology = ["not", "a", "mapping"]
    assert _qualify(native, api) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("UUID", "foreign-tap"),
        ("bundles", ("com.example.app",)),
        ("exclusive", False),
        ("processes", (501,)),
    ],
)
def test_readback_mismatch_yields_none(native, field, value):
    api = FakeAPI()
    api.description.fields[field] = value
    assert _qualify(native, api) is None


def _verified(**overrides):
    values = {"tap_uuid": "fixture-tap", "bundle_ids": ("com.example.app",)}
    values.update(overrides)
    return VerifiedDescription(exclusive=values.pop("exclusive", False), **values)


def _filtered_api(**fields):
    api = FakeAPI()
    api.description.fields.update(bundles=("com.example.app",), exclusive=False)
    api.description.fields.update(fields)
    return api


def test_a_kept_tap_reading_exactly_the_verified_filter_qualifies(native):
    api = _filtered_api()
    assert _qualify(native, api) is None  # not the baseline on its own
    result = qualify_same_tap(
        native,
        api,
        capture_generation=3,
        build_id=BUILD,
        cfg=OPEN,
        verified=_verified(),
    )
    assert result is not None and result == _qualify(native, FakeAPI())


@pytest.mark.parametrize(
    "fields,verified",
    [
        ({"bundles": ("com.example.other",)}, {}),
        ({"exclusive": True}, {}),
        ({"restore": False}, {}),
        ({"mute": 1}, {}),
        ({"processes": (501,)}, {}),
        ({"UUID": "foreign-tap"}, {}),
        ({}, {"tap_uuid": "foreign-tap"}),
    ],
)
def test_any_drift_from_the_verified_filter_yields_none(native, fields, verified):
    result = qualify_same_tap(
        native,
        _filtered_api(**fields),
        capture_generation=3,
        build_id=BUILD,
        cfg=OPEN,
        verified=_verified(**verified),
    )
    assert result is None


def test_gate_closed_ignores_a_verified_filter_without_any_hal_read(native):
    api = _filtered_api()
    result = qualify_same_tap(
        native,
        api,
        capture_generation=3,
        build_id=BUILD,
        cfg=CLOSED,
        verified=_verified(),
    )
    assert result is None and api.calls == []


def test_unreadable_description_yields_none(native):
    api = FakeAPI()
    api.read_error = OSError("tdsc unavailable")
    assert _qualify(native, api) is None


@pytest.mark.parametrize("generation", [-1, True, 1.5, None, "2"])
def test_invalid_generation_yields_none(native, generation):
    api = FakeAPI()
    assert _qualify(native, api, generation=generation) is None
    assert api.calls == []


@pytest.mark.parametrize("build_id", ["", None, 7])
def test_invalid_build_id_yields_none(native, build_id):
    assert (
        qualify_same_tap(
            native,
            FakeAPI(),
            capture_generation=1,
            build_id=build_id,
            cfg=OPEN,
        )
        is None
    )


def test_qualification_never_writes_the_tap_description(native):
    api = FakeAPI()
    assert _qualify(native, api) is not None  # set_description would raise


# ---------------------------------------------------------------------------
# Candidate id
# ---------------------------------------------------------------------------


def test_candidate_id_changes_with_every_input():
    base = {
        "tap_uuid": "tap-a",
        "aggregate_uid": "agg-a",
        "capture_generation": 1,
        "build_id": "build-a",
    }
    seen = {candidate_id(**base)}
    for key, value in (
        ("tap_uuid", "tap-b"),
        ("aggregate_uid", "agg-b"),
        ("capture_generation", 2),
        ("build_id", "build-b"),
    ):
        seen.add(candidate_id(**{**base, key: value}))
    assert len(seen) == 5
    assert all(re.fullmatch(r"[0-9a-f]{40}", item) for item in seen)
    assert candidate_id(**base) == candidate_id(**base)


def test_candidate_id_has_no_field_boundary_collisions():
    one = candidate_id(
        tap_uuid="ab", aggregate_uid="c", capture_generation=1, build_id="x"
    )
    two = candidate_id(
        tap_uuid="a", aggregate_uid="bc", capture_generation=1, build_id="x"
    )
    assert one != two


def test_candidate_id_across_generations_never_matches_the_binding_receipt(native):
    from scarecrow.routing_activation import _issue_binding_receipt

    first = _qualify(native, FakeAPI(), generation=1)[1]
    second = _qualify(native, FakeAPI(), generation=2)[1]
    assert first != second

    def expected(cid):
        return BindingReceipt(cid, 31, "fixture-tap", 71, 1, 2, 3, 1, True)

    receipt = _issue_binding_receipt(expected(first))
    assert binding_reason(receipt, expected(first)) is None
    assert binding_reason(receipt, expected(second)) == (
        "binding receipt mismatch: candidate_id"
    )
    assert binding_reason(receipt, expected("")) == (
        "binding receipt mismatch: candidate_id"
    )
