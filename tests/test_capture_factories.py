"""Contracts for the typed capture construction bundle."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch

import pytest

from scarecrow.app import ScarecrowApp
from scarecrow.capture_factories import CaptureFactories, CaptureFactoryBundle


def _factory(*_args, **_kwargs):
    return object()


def _bundle() -> CaptureFactories:
    return CaptureFactories(
        session_factory=_factory,
        recorder_factory=_factory,
        system_capture_factory=_factory,
        aec_factory=_factory,
        aggregate_factory=_factory,
        batch_factory=_factory,
        device_provider=_factory,
        input_switcher=_factory,
        destroy_aggregate_factory=_factory,
    )


def test_bundle_exposes_each_construction_role_and_is_immutable() -> None:
    bundle = _bundle()

    assert CaptureFactoryBundle is CaptureFactories
    assert bundle.session is bundle.session_factory
    assert bundle.recorder is bundle.recorder_factory
    assert bundle.system_capture is bundle.system_capture_factory
    assert bundle.aec is bundle.aec_factory
    assert bundle.aggregate is bundle.aggregate_factory
    assert bundle.batch is bundle.batch_factory
    assert bundle.devices is bundle.device_provider

    with pytest.raises(FrozenInstanceError):
        bundle.recorder_factory = _factory  # type: ignore[misc]


def test_bundle_overrides_do_not_mutate_production_defaults() -> None:
    defaults = CaptureFactories.defaults()
    fake_recorder = _factory
    overridden = replace(defaults, recorder_factory=fake_recorder)

    assert overridden.recorder_factory is fake_recorder
    assert defaults.recorder_factory is not fake_recorder


def test_app_uses_explicit_bundle_without_default_hardware_resolution() -> None:
    """An injected bundle must prevent every default construction path."""

    def _hardware_tripwire(*_args, **_kwargs):
        raise AssertionError("default hardware construction was reached")

    batch_sentinel = object()

    def _batch_factory(_bindings):
        return batch_sentinel

    factories = CaptureFactories(
        session_factory=_hardware_tripwire,
        recorder_factory=_hardware_tripwire,
        system_capture_factory=_hardware_tripwire,
        aec_factory=_hardware_tripwire,
        aggregate_factory=_hardware_tripwire,
        batch_factory=_batch_factory,
        device_provider=_hardware_tripwire,
        input_switcher=_hardware_tripwire,
        destroy_aggregate_factory=_hardware_tripwire,
    )

    with (
        patch.object(
            CaptureFactories,
            "for_app",
            side_effect=AssertionError("for_app() was reached"),
        ),
        patch.object(
            CaptureFactories,
            "defaults",
            side_effect=AssertionError("defaults() was reached"),
        ),
    ):
        app = ScarecrowApp(factories=factories, sys_audio=False)

    assert app._factories is factories
    assert app._batch is batch_sentinel
