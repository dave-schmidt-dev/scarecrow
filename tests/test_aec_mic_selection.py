"""Tests for AEC aggregate mic selection across startup, switch, and refresh."""

from __future__ import annotations

from unittest.mock import Mock, patch

from scarecrow import _coreaudio, capture_factories, devices
from scarecrow.aec_capture import capture as aec_capture
from scarecrow.devices import input_device_uid
from tests import native_pipeline_harness as native

TABLE = {
    10: ("Synthetic PCM", "synthetic-default-uid", True),
    12: ("USB Mic", "usb-out-uid", False),
    13: ("USB Mic", "com.scarecrow.mictap-x", True),
    11: ("USB Mic", "usb-mic-uid", True),
}


def _fake_list_device_ids() -> list[int]:
    return list(TABLE.keys())


def _fake_get_string_property(device_id: int, selector: int) -> str | None:
    entry = TABLE.get(device_id)
    if entry is None:
        return None
    if selector == _coreaudio.PROP_DEVICE_NAME:
        return entry[0]
    if selector == _coreaudio.PROP_DEVICE_UID:
        return entry[1]
    return None


def _fake_has_input_streams(device_id: int) -> bool:
    entry = TABLE.get(device_id)
    return entry[2] if entry is not None else False


def _install_coreaudio_fakes(monkeypatch) -> None:
    monkeypatch.setattr(_coreaudio, "list_device_ids", _fake_list_device_ids)
    monkeypatch.setattr(_coreaudio, "get_string_property", _fake_get_string_property)
    monkeypatch.setattr(_coreaudio, "has_input_streams", _fake_has_input_streams)


def test_input_device_uid_resolution(monkeypatch) -> None:
    """input_device_uid resolves device UID or default input, filtering non-inputs."""
    _install_coreaudio_fakes(monkeypatch)

    assert input_device_uid("USB Mic") == "usb-mic-uid"

    with patch(
        "sounddevice.query_devices",
        return_value={"name": "Synthetic PCM", "max_input_channels": 2},
    ):
        assert input_device_uid(None) == "synthetic-default-uid"

    assert input_device_uid("Missing") is None

    monkeypatch.setattr(
        _coreaudio,
        "list_device_ids",
        Mock(side_effect=RuntimeError("CoreAudio failure")),
    )
    assert input_device_uid("USB Mic") is None


async def test_aec_mic_selection_start_switch_and_topology(monkeypatch) -> None:
    """Verify AEC aggregate mic_uid across start, input switch, and topology."""
    _install_coreaudio_fakes(monkeypatch)

    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
        # Start assertions
        capture_factories.aggregate_factory.assert_called_with(
            mic_uid="synthetic-default-uid"
        )
        assert owner.aec_capture._mic_uid == "synthetic-default-uid"
        assert owner.aec_capture._handle.mic_uid == "synthetic-default-uid"

        # Switch assertions
        two_devices = [
            {
                "default_samplerate": 48000,
                "max_input_channels": 2,
                "name": "Synthetic PCM",
            },
            {
                "default_samplerate": 48000,
                "max_input_channels": 2,
                "name": "USB Mic",
            },
        ]

        def query_devices_override(*args, **kwargs):
            if not args and not kwargs:
                return two_devices
            device = kwargs.get("device", args[0] if args else None)
            if isinstance(device, int) and 0 <= device < len(two_devices):
                return two_devices[device]
            return {
                "default_samplerate": 48000,
                "max_input_channels": 2,
                "name": "Synthetic PCM",
            }

        with patch("sounddevice.query_devices", side_effect=query_devices_override):
            owner.switch_input(1)

            assert aec_capture.create_mic_tap_aggregate.call_args[0][0] == "usb-mic-uid"
            assert owner.aec_capture._mic_uid == "usb-mic-uid"
            assert owner.aec_capture._handle.mic_uid == "usb-mic-uid"

            # Topology refresh after switch
            owner._ca_baseline_session = owner.session
            owner._ca_device_count, owner._ca_device_uids = 4, None
            topology = devices.DeviceTopology(count=3, uids=frozenset({"external"}))
            with patch(
                "scarecrow.devices.snapshot_device_topology", return_value=topology
            ):
                assert owner.sync_audio_devices_if_stale()
                native._bounded_wait(
                    lambda: owner._runtime.lifecycle.active is None,
                    "INV9 topology refresh",
                )

            assert owner.aec_capture._handle.mic_uid == "usb-mic-uid"
