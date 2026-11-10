"""Tests for audio-process enumeration helpers in scarecrow._coreaudio.

Mocks ``scarecrow._coreaudio._ca.AudioObjectGetPropertyData`` (and
``AudioObjectGetPropertyDataSize`` where needed) directly at the C-library
shim level.  No real CoreAudio calls are made.

``AudioObjectGetPropertyData`` argtypes (positional indices):
  0 -c_uint32            inObjectID
  1 -POINTER(AOPA)       inAddress
  2 -c_uint32            inQualifierDataSize
  3 -c_void_p            inQualifierData
  4 -POINTER(c_uint32)   ioDataSize   (arrives as CArgObject from byref())
  5 -c_void_p            outData      (arrives as CArgObject or raw array)

When ctypes ``byref()`` objects pass through a non-ctypes (mock) function,
they arrive as ``_ctypes.CArgObject`` instances.  The underlying ctypes object
is accessible via ``arg._obj``; for scalar types set ``arg._obj.value``.  For
array arguments passed directly (not via byref), ``ctypes.memmove`` works on
the object itself.

Helper: _install_property_response(mock_fn, *, value, kind)
  Wires mock_fn.side_effect to write the correct value into the outData
  buffer (arg index 5) and update ioDataSize (arg index 4), then return 0.
  kind is one of "uint32" | "array_uint32" | "cfstring".

``AudioObjectGetPropertyDataSize`` argtypes (positional indices):
  0 -c_uint32            inObjectID
  1 -POINTER(AOPA)       inAddress
  2 -c_uint32            inQualifierDataSize
  3 -c_void_p            inQualifierData
  4 -POINTER(c_uint32)   ioDataSize   (arrives as CArgObject from byref())

Helper: _install_size_response(mock_fn, *, byte_count)
  Wires mock_fn.side_effect to set ioDataSize to byte_count and return 0.
"""

from __future__ import annotations

import ctypes
from unittest.mock import MagicMock, patch

import pytest

import scarecrow._coreaudio as _mod

# Captured at import: conftest pins list_device_ids for every test.
_REAL_LIST_DEVICE_IDS = _mod.list_device_ids


@pytest.mark.parametrize(
    "status,size,rate,expected",
    [
        (0, 8, 24000.0, 24000.0),
        (0, 8, 48000.0, 48000.0),
        (1, 8, 24000.0, None),
        (0, 4, 24000.0, None),
        (0, 8, 0.0, None),
        (0, 8, -1.0, None),
        (0, 8, float("nan"), None),
        (0, 8, float("inf"), None),
    ],
)
def test_nominal_sample_rate_requires_valid_float64(status, size, rate, expected):
    def read(device, address, qualifier_size, qualifier, data_size, data):
        assert device == 42
        assert address._obj.mSelector == _mod.PROP_NOMINAL_SAMPLE_RATE
        assert address._obj.mScope == _mod.SCOPE_GLOBAL
        data_size._obj.value = size
        data._obj.value = rate
        return status

    with patch.object(_mod._ca, "AudioObjectGetPropertyData", side_effect=read):
        assert _mod.get_device_sample_rate(42) == expected


# ---------------------------------------------------------------------------
# Buffer-writing helpers
# ---------------------------------------------------------------------------


def _install_size_response(mock_fn: MagicMock, *, byte_count: int) -> None:
    """Wire mock_fn.side_effect to set ioDataSize to byte_count and return 0.

    Args:
        mock_fn: The MagicMock for AudioObjectGetPropertyDataSize.
        byte_count: The number of bytes to report.
    """

    def _side_effect(*args):
        # args[4] = ioDataSize ptr (CArgObject wrapping c_uint32)
        args[4]._obj.value = byte_count
        return 0

    mock_fn.side_effect = _side_effect


def _install_property_response(
    mock_fn: MagicMock,
    *,
    value: object,
    kind: str,
) -> None:
    """Wire mock_fn.side_effect to write value into the outData buffer.

    Args:
        mock_fn: The MagicMock for AudioObjectGetPropertyData.
        value: The value to write. For "uint32": int. For "array_uint32":
            list[int]. For "cfstring": str (only the non-NULL sentinel is
            written here; the caller must also patch CFStringGetCString).
        kind: One of "uint32", "array_uint32", "cfstring".
    """

    def _side_effect(*args):
        # args[4] = ioDataSize ptr (CArgObject wrapping c_uint32)
        # args[5] = outData (CArgObject wrapping a scalar, or a raw ctypes array)
        io_size_ptr = args[4]
        out_data_ptr = args[5]

        if kind == "uint32":
            io_size_ptr._obj.value = 4
            out_data_ptr._obj.value = int(value)

        elif kind == "array_uint32":
            ids = list(value)
            io_size_ptr._obj.value = len(ids) * 4
            # Production code passes the (c_uint32 * n)() array directly,
            # so out_data_ptr is the raw ctypes array — memmove works on it.
            import struct

            raw = struct.pack(f"<{len(ids)}I", *ids)
            ctypes.memmove(out_data_ptr, raw, len(raw))

        elif kind == "cfstring":
            # Write a non-NULL sentinel into the c_void_p output slot so
            # get_string_property doesn't short-circuit before CFStringGetCString.
            io_size_ptr._obj.value = ctypes.sizeof(ctypes.c_void_p)
            out_data_ptr._obj.value = 0xDEADBEEF

        return 0

    mock_fn.side_effect = _side_effect


# ---------------------------------------------------------------------------
# get_audio_process_list
# ---------------------------------------------------------------------------


class TestGetAudioProcessList:
    def test_happy(self) -> None:
        ids = [101, 202, 303]

        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyDataSize") as mock_size,
            patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data,
        ):
            _install_size_response(mock_size, byte_count=len(ids) * 4)
            _install_property_response(mock_data, value=ids, kind="array_uint32")
            result = _mod.get_audio_process_list()

        assert result == ids

    def test_size_failure(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyDataSize", return_value=1):
            result = _mod.get_audio_process_list()
        assert result == []

    def test_data_failure(self) -> None:
        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyDataSize") as mock_size,
            patch.object(_mod._ca, "AudioObjectGetPropertyData", return_value=1),
        ):
            _install_size_response(mock_size, byte_count=12)
            result = _mod.get_audio_process_list()

        assert result == []


class TestListDeviceIds:
    def test_happy(self) -> None:
        ids = [7, 8]
        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyDataSize") as mock_size,
            patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data,
        ):
            _install_size_response(mock_size, byte_count=len(ids) * 4)
            _install_property_response(mock_data, value=ids, kind="array_uint32")
            assert _REAL_LIST_DEVICE_IDS() == ids

    def test_failed_query_raises_instead_of_reporting_no_devices(self) -> None:
        # An empty list read as "every device unplugged" and moved the
        # topology baseline; a failed read must leave the baseline unset.
        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyDataSize", return_value=1),
            pytest.raises(OSError),
        ):
            _REAL_LIST_DEVICE_IDS()
        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyDataSize") as mock_size,
            patch.object(_mod._ca, "AudioObjectGetPropertyData", return_value=1),
        ):
            _install_size_response(mock_size, byte_count=8)
            with pytest.raises(OSError):
                _REAL_LIST_DEVICE_IDS()

    def test_topology_snapshot_is_unset_when_enumeration_fails(self) -> None:
        from scarecrow.devices import snapshot_device_topology

        with patch.object(_mod, "list_device_ids", side_effect=OSError("refused")):
            assert snapshot_device_topology() is None


# ---------------------------------------------------------------------------
# get_audio_process_pid
# ---------------------------------------------------------------------------


class TestGetAudioProcessPid:
    def test_happy(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data:
            _install_property_response(mock_data, value=12345, kind="uint32")
            result = _mod.get_audio_process_pid(42)
        assert result == 12345

    def test_failure(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData", return_value=1):
            result = _mod.get_audio_process_pid(42)
        assert result is None


# ---------------------------------------------------------------------------
# get_audio_process_bundle_id
# ---------------------------------------------------------------------------


class TestGetAudioProcessBundleId:
    def test_happy(self) -> None:
        bundle = "us.zoom.xos"

        def _cfstr_effect(cfref, buf, buf_len, encoding):
            encoded = bundle.encode("utf-8")
            ctypes.memmove(buf, encoded, len(encoded))
            ctypes.memset(ctypes.addressof(buf) + len(encoded), 0, 1)
            return True

        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyDataSize") as mock_size,
            patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data,
            patch.object(_mod._cf, "CFStringGetCString") as mock_cfstr,
            # The fake writes a sentinel, not a real CFString; releasing it
            # for real would crash. The release itself is still asserted.
            patch.object(_mod._cf, "CFRelease") as mock_release,
        ):
            _install_size_response(mock_size, byte_count=ctypes.sizeof(ctypes.c_void_p))
            _install_property_response(mock_data, value=bundle, kind="cfstring")
            mock_cfstr.side_effect = _cfstr_effect
            result = _mod.get_audio_process_bundle_id(99)

        assert result == bundle
        mock_release.assert_called_once()

    def test_failure(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyDataSize", return_value=1):
            result = _mod.get_audio_process_bundle_id(99)
        assert result is None


# ---------------------------------------------------------------------------
# get_audio_process_is_running_output
# ---------------------------------------------------------------------------


class TestGetAudioProcessIsRunningOutput:
    def test_true(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data:
            _install_property_response(mock_data, value=1, kind="uint32")
            result = _mod.get_audio_process_is_running_output(42)
        assert result is True

    def test_false(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data:
            _install_property_response(mock_data, value=0, kind="uint32")
            result = _mod.get_audio_process_is_running_output(42)
        assert result is False

    def test_failure(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData", return_value=1):
            result = _mod.get_audio_process_is_running_output(42)
        assert result is False


# ---------------------------------------------------------------------------
# translate_pid_to_audio_object
# ---------------------------------------------------------------------------


class TestTranslatePidToAudioObject:
    def test_happy(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data:
            _install_property_response(mock_data, value=555, kind="uint32")
            result = _mod.translate_pid_to_audio_object(1234)
        assert result == 555

    def test_zero_returns_none(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData") as mock_data:
            _install_property_response(mock_data, value=0, kind="uint32")
            result = _mod.translate_pid_to_audio_object(1234)
        assert result is None

    def test_failure(self) -> None:
        with patch.object(_mod._ca, "AudioObjectGetPropertyData", return_value=1):
            result = _mod.translate_pid_to_audio_object(1234)
        assert result is None


class TestStrictBundleIdentity:
    def test_actual_release_guard_skips_null_success_and_failed_status(self):
        import pytest

        for status in (0, 1):

            def empty(*args, _status=status):
                args[5]._obj.value = None
                return _status

            with (
                patch.object(_mod._ca, "AudioObjectGetPropertyData", side_effect=empty),
                patch.object(_mod._cf, "CFRelease") as release,
            ):
                if status:
                    with pytest.raises(RuntimeError):
                        _mod.get_audio_process_bundle_identity(101)
                else:
                    assert _mod.get_audio_process_bundle_identity(101) is None
                release.assert_not_called()

    def test_failed_identity_read_raises_and_releases_returned_reference(self):
        import pytest

        def failed(*args):
            args[5]._obj.value = 123
            return 1

        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyData", side_effect=failed),
            patch.object(_mod._cf, "CFRelease") as release,
        ):
            with pytest.raises(RuntimeError):
                _mod.get_audio_process_bundle_identity(101)
            assert release.call_args.args[0].value == 123

    def test_success_and_failed_conversion_release_cf_reference(self):
        import pytest

        def data(*args):
            args[5]._obj.value = 123
            return 0

        def string(_value, buffer, _size, _encoding):
            buffer.value = b"com.exact.helper"
            return True

        with (
            patch.object(_mod._ca, "AudioObjectGetPropertyData", side_effect=data),
            patch.object(_mod._cf, "CFStringGetCString", side_effect=string) as decode,
            patch.object(_mod._cf, "CFStringGetLength", return_value=16),
            patch.object(_mod._cf, "CFRelease") as release,
        ):
            assert _mod.get_audio_process_bundle_identity(101) == "com.exact.helper"
            decode.side_effect = lambda *_args: False
            with pytest.raises(RuntimeError):
                _mod.get_audio_process_bundle_identity(101)
            assert release.call_count == 2


def test_oversized_successfully_read_identity_is_diagnostic_without_conversion():
    def data(*args):
        args[5]._obj.value = 123
        return 0

    with (
        patch.object(_mod._ca, "AudioObjectGetPropertyData", side_effect=data),
        patch.object(_mod._cf, "CFStringGetLength", return_value=300),
        patch.object(_mod._cf, "CFStringGetCString") as decode,
        patch.object(_mod._cf, "CFRelease") as release,
    ):
        assert _mod.get_audio_process_bundle_identity(101) == ""
        decode.assert_not_called()
        assert release.call_count == 1
