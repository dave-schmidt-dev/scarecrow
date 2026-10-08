"""Contracts for the typed capture construction bundle."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch

import pytest

from scarecrow.capture_factories import CaptureFactories, CaptureFactoryBundle
from scarecrow.native_runtime import RuntimeCoordinator, ScarecrowHeadlessCaptureOwner
from tests.native_pipeline_harness import native_pipeline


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


async def test_app_uses_explicit_bundle_without_default_hardware_resolution() -> None:
    """Native counterpart: actual constructors use the explicit immutable bundle."""
    async with native_pipeline(sys_audio=True, start=False) as fixture:
        constructed = []
        original = fixture._factories.batch_factory

        def batch_factory(bindings):
            batch = original(bindings)
            constructed.append(batch)
            return batch

        factories = replace(fixture._factories, batch_factory=batch_factory)
        with (
            patch.object(
                CaptureFactories, "for_app", side_effect=AssertionError("for_app")
            ),
            patch.object(
                CaptureFactories, "defaults", side_effect=AssertionError("defaults")
            ),
        ):
            owner = ScarecrowHeadlessCaptureOwner(
                cfg=fixture._cfg, factories=factories, sys_audio=True
            )
            runtime = RuntimeCoordinator(
                capture=owner, recordings_root=fixture._cfg.DEFAULT_RECORDINGS_DIR
            )
            try:
                response = runtime.dispatch(
                    {"command": "start", "request_id": "bundle"}
                )
                assert response.ok, response.error
                assert owner._factories is factories and constructed == [owner._batch]
                assert owner.session is not None and owner.audio_recorder._stream.active
                assert (
                    owner.aec_capture._stream.active and owner.sys_capture is not None
                )
                threads = [
                    owner._poll_thread,
                    owner.audio_recorder._writer_thread,
                    owner.sys_capture._writer_thread,
                    owner.aec_capture._processing_thread,
                ]
                assert runtime.dispatch(
                    {"command": "stop", "request_id": "bundle-stop"}
                ).ok
                assert all(not thread.is_alive() for thread in threads)
                owner.complete_postprocessing()
            finally:
                runtime.shutdown()
                runtime.lifecycle.close()
                owner.close_capture_controls()
