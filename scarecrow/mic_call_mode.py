"""Detect macOS call voice processing on the built-in mic and size its make-up gain.

When another app (FaceTime, Teams, Zoom) turns on macOS voice processing, the
built-in microphone switches from its normal 1-channel processed stream to its
raw 3-channel array, and every other client receives speech about 32 dB
quieter (owner measurements 2026-10-21: -30 dBFS normal, -63 dBFS in call
mode, the same words recoverable after make-up gain). Scarecrow then records a
mic that looks silent. The channel count returns to 1 within about a second of
the call ending, so it is a live, polled detector that needs no stream reopen.

Only the built-in microphone is handled: it is the only device with a measured
signature, and other devices legitimately expose several channels.
"""

from __future__ import annotations

BUILT_IN_MIC_UID = "BuiltInMicrophoneDevice"
# Measured drop was 32-33 dB on two owner readings; 32 dB restores normal
# speech level without pushing loud speech into clipping.
CALL_MODE_GAIN_DB = 32.0
CALL_MODE_GAIN = 10.0 ** (CALL_MODE_GAIN_DB / 20.0)
_NORMAL_BUILT_IN_CHANNELS = 1


def call_mode_from_channels(mic_uid: str | None, channels: int | None) -> bool | None:
    """Classify one channel-count reading.

    Args:
        mic_uid: CoreAudio UID of the mic being recorded.
        channels: Its current total input channel count, or None if unread.

    Returns:
        True when the built-in mic shows the call-mode raw array, False when it
        shows its normal layout or the mic is not the built-in one, None when
        the reading failed (callers keep the previous state).
    """
    if mic_uid != BUILT_IN_MIC_UID:
        return False
    if channels is None or channels <= 0:
        return None
    return channels > _NORMAL_BUILT_IN_CHANNELS


def read_call_mode(mic_uid: str | None) -> bool | None:
    """Read the live call-mode state of *mic_uid* from CoreAudio."""
    if mic_uid != BUILT_IN_MIC_UID:
        return False
    try:
        from scarecrow import _coreaudio

        for device_id in _coreaudio.devices_with_string_property(
            _coreaudio.PROP_DEVICE_UID, mic_uid
        ):
            return call_mode_from_channels(
                mic_uid, _coreaudio.input_channel_count(device_id)
            )
    except (OSError, AttributeError, ValueError):
        return None
    return None
