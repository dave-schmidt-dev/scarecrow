"""Content-free diagnostics from rejected real binding algorithms; no native IO."""

from types import SimpleNamespace

import pytest

from scarecrow.tap_routing_binding import (
    MAX_APP_OBSERVATIONS,
    CATapRoutingBinding,
    RoutingBindingUnavailableError,
)
from tests.test_app_audio_qualification import FakeProbe, module
from tests.test_tap_routing_owner import APP, STOPPED, Description, production_case


@pytest.fixture(autouse=True)
def injected_native_version(monkeypatch):
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.native_macos_version", lambda: (26, 0, 1)
    )


def rejected(field, value):
    """Exercise the full production algorithm with its declared synthetic API."""
    adapter, api, binding, desired, expected = production_case()
    desired.bundle_ids, desired.exclusive = (APP, STOPPED), True
    api.on_set = lambda: api.description.fields.__setitem__(field, value)
    with pytest.raises(RoutingBindingUnavailableError) as caught:
        adapter.verify_production(binding, desired, lambda: True, expected=expected)
    assert caught.value.args == ("existing tap description readback mismatch",)
    assert [entry[0] for entry in api.calls] == ["read", "set", "read"]
    return caught.value


def qualify_rejected(error):
    """Drive the same error through actual apply and the qualifier exception path."""
    probe, progress = FakeProbe(), []
    vars(probe).update(
        args=SimpleNamespace(candidate="a" * 40),
        apps=[(None, None, "selected")],
        own_ids={"recorder"},
        binding=None,
        progress=progress.append,
    )

    def verify(*args, **kwargs):
        assert probe.policy_error_kind == "unknown"
        assert probe.policy_readback_mismatches is None
        if probe.mode == "exclude":
            raise error

    probe.adapter = SimpleNamespace(verify_production=verify)
    with pytest.raises(RoutingBindingUnavailableError) as caught:
        probe.apply("exclude")
    assert caught.value is error
    probe.apply("include")
    assert probe.policy_readback_mismatches is None
    result = module.qualify(
        probe, candidate="a" * 40, progress=progress.append, live=True
    )
    assert set(result["checks"]) == {"all", "include"} and probe.closed
    assert probe.observed == ["all", "include"]
    assert result["state"] == "unavailable"
    assert not result["qualified"] and not result["synthetic_verified"]
    assert "private" not in module.json.dumps(result) + str(progress)
    return result["qualification_failure"]


@pytest.mark.parametrize(
    "field,value,labels",
    [
        ("bundles", (APP, STOPPED, "private-extra"), ["bundle_membership"]),
        ("bundles", (APP, "private-bundle"), ["bundle_membership"]),
        ("bundles", (APP, STOPPED, STOPPED), ["bundle_multiplicity"]),
        ("bundles", (APP, APP), ["bundle_membership", "bundle_multiplicity"]),
        ("bundles", (APP,), ["bundle_membership"]),
        ("bundles", ({"private": "identity"},), ["type", "unknown"]),
        ("UUID", "private-uuid", ["uuid"]),
        ("exclusive", False, ["exclusive"]),
        ("exclusive", 1, ["exclusive", "type"]),
        ("restore", False, ["restore"]),
        ("restore", 1, ["restore", "type"]),
        ("mute", 1, ["mute"]),
        ("mute", False, ["mute", "type"]),
        ("name", "private-name", ["preserved"]),
        ("private", False, ["preserved"]),
        ("mono", True, ["preserved"]),
        ("mixdown", False, ["preserved"]),
        ("device", "private-device", ["preserved"]),
        ("stream", 8, ["preserved"]),
        ("stream", "private-stream", ["preserved", "type"]),
    ],
)
def test_real_readback_failure_labels_and_qualifier_envelope(field, value, labels):
    error = rejected(field, value)
    assert list(error.readback_mismatches) == labels
    assert qualify_rejected(error) == dict(
        stage="policy_apply", error_kind="readback", readback_mismatches=labels
    )


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        "private",
        {"private": "identity"},
        [object()],
        ["uuid", "private"],
        ["uuid"] * 11,
    ],
)
def test_malformed_exception_metadata_is_unknown_and_preserves_original_error(metadata):
    error = rejected("bundles", (APP, "private-bundle"))
    error.readback_mismatches = metadata
    failure = qualify_rejected(error)
    if metadata is None:
        assert "readback_mismatches" not in failure
    else:
        assert failure["readback_mismatches"] == ["unknown"]


def test_malformed_diagnostic_getter_cannot_replace_original_readback_failure():
    adapter, api, binding, desired, expected = production_case()
    desired.bundle_ids = (APP, STOPPED)

    def changed():
        api.description.fields["bundles"] = (APP,)
        api.description.name = lambda: (_ for _ in ()).throw(ValueError("private"))

    api.on_set = changed
    with pytest.raises(RoutingBindingUnavailableError) as caught:
        adapter.verify_production(binding, desired, lambda: True, expected=expected)
    assert caught.value.args == ("existing tap description readback mismatch",)
    assert caught.value.readback_mismatches == ("bundle_membership", "unknown")
    assert qualify_rejected(caught.value)["readback_mismatches"] == [
        "bundle_membership",
        "unknown",
    ]


def test_success_does_not_compute_diagnostics_or_gain_production_receipt(monkeypatch):
    adapter, _api, binding, desired, expected = production_case()
    monkeypatch.setattr(
        adapter, "_readback_mismatches", lambda *a: pytest.fail("called on success")
    )
    result = adapter.verify_production(
        binding, desired, lambda: True, expected=expected
    )
    assert result["state"] == "verified" and result["receipt"] is None
    assert result["evidence_kind"] == "synthetic-catap-readback"


@pytest.mark.parametrize("kind", ["prepared", "copy_setter", "context", "topology"])
def test_nonreadback_policy_failures_never_emit_field_metadata(kind):
    reason = next(
        reason
        for reason, mapped in module._POLICY_ERROR_REASONS.items()
        if mapped == kind
    )
    error = RoutingBindingUnavailableError(reason)
    error.readback_mismatches = ["uuid"]
    failure = qualify_rejected(error)
    assert failure == {"stage": "policy_apply", "error_kind": kind}


@pytest.mark.parametrize("stage", ["initial_identity", "observe"])
def test_nonpolicy_stage_never_emits_even_valid_stale_metadata(stage):
    probe = FakeProbe()
    probe.policy_error_kind, probe.policy_readback_mismatches = "readback", ["uuid"]

    def failed():
        raise RuntimeError("private")

    setattr(probe, "identity" if stage == "initial_identity" else "observe", failed)
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    assert result["qualification_failure"] == {
        "stage": stage,
        "error_kind": "exception",
    }
    assert probe.closed and not result["qualified"] and not result["synthetic_verified"]


@pytest.mark.parametrize("exclusive", [False, True], ids=["include", "exclude"])
@pytest.mark.parametrize("reordered_prepared", [False, True])
def test_reordered_bundle_criteria_keep_same_graph_and_actual_readback(
    monkeypatch, exclusive, reordered_prepared
):
    adapter, api, binding, desired, expected = production_case()
    desired.bundle_ids, desired.exclusive = (APP, STOPPED), exclusive
    if reordered_prepared:
        original_selector = Description.__getattr__

        def selector(description, name):
            original = original_selector(description, name)
            if name == "setBundleIDs_":
                return lambda values: original(tuple(reversed(values)))
            return original

        monkeypatch.setattr(Description, "__getattr__", selector)
    api.on_set = lambda: api.description.fields.__setitem__("bundles", (STOPPED, APP))
    result = adapter.verify_production(
        binding, desired, lambda: True, expected=expected
    )
    assert api.calls == [
        ("read", binding.tap_id),
        ("set", binding.tap_id),
        ("read", binding.tap_id),
    ]
    assert (result["tap_id"], result["tap_uuid"], result["aggregate_id"]) == (
        binding.tap_id,
        binding.tap_uuid,
        binding.aggregate_id,
    )
    assert result["bundle_ids"] == list(api.description.bundleIDs()) == [STOPPED, APP]
    assert result["bundle_ids"] != list(desired.bundle_ids)
    assert (
        result["exclusive"] is exclusive and result["process_restore_enabled"] is True
    )
    assert result["mute_behavior"] == 0 and result["state"] == "verified"
    assert (
        result["receipt"] is None
        and result["evidence_kind"] == "synthetic-catap-readback"
    )
    assert "bundle_order" not in module._readback_labels(["bundle_order"])


class NonStringBundle:
    def __str__(self):
        pytest.fail("bundle values must never be coerced to strings")


@pytest.mark.parametrize(
    "values",
    [
        (1,),
        (True,),
        (APP.encode(),),
        (NonStringBundle(),),
        ("",),
        (" leading",),
        ("embedded space",),
        ("control\x00",),
        ("x" * 256,),
        (APP,) * (MAX_APP_OBSERVATIONS + 1),
    ],
)
@pytest.mark.parametrize("stage", ["prepared", "readback"])
def test_invalid_bundle_values_reject_before_receipt_without_string_coercion(
    values, stage
):
    adapter, api, binding, desired, expected = production_case()
    if stage == "prepared":
        desired.bundle_ids = values
    else:
        api.on_set = lambda: api.description.fields.__setitem__("bundles", values)
    with pytest.raises(RoutingBindingUnavailableError) as caught:
        adapter.verify_production(binding, desired, lambda: True, expected=expected)
    if stage == "prepared":
        assert caught.value.args == ("stale or invalid prepared description",)
        assert api.calls == [("read", binding.tap_id)]
    else:
        assert caught.value.args == ("existing tap description readback mismatch",)
        assert caught.value.readback_mismatches == ("type", "unknown")
        assert qualify_rejected(caught.value)["readback_mismatches"] == [
            "type",
            "unknown",
        ]


@pytest.mark.parametrize(
    "key", ["tap_uuid", "bundle_ids", "exclusive", "restore", "mute"]
)
@pytest.mark.parametrize("bad_side", ["actual", "expected"])
def test_policy_comparator_rejects_missing_or_extra_key_shape(key, bad_side):
    expected = dict(
        tap_uuid="fixture", bundle_ids=(APP,), exclusive=False, restore=True, mute=0
    )
    actual = dict(expected)
    malformed = actual if bad_side == "actual" else expected
    malformed.pop(key)
    assert not CATapRoutingBinding._policy_fields_match(actual, expected)
    malformed[key] = "unused"
    malformed["private-extra-key"] = None
    assert not CATapRoutingBinding._policy_fields_match(actual, expected)


def test_multiset_comparison_preserves_requested_duplicate_counts():
    expected = dict(
        tap_uuid="fixture",
        bundle_ids=(APP, APP, STOPPED),
        exclusive=True,
        restore=True,
        mute=0,
    )
    actual = {**expected, "bundle_ids": (STOPPED, APP, APP)}
    assert CATapRoutingBinding._policy_fields_match(actual, expected)
    for wrong in ((APP, STOPPED), (APP, APP, APP, STOPPED)):
        assert not CATapRoutingBinding._policy_fields_match(
            {**actual, "bundle_ids": wrong}, expected
        )
