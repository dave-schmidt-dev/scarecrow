"""Manual-backlog compaction of recordings that predate ``archive_spans.json``.

The registry-free path is an explicit opt-in used only by a manual backlog
run. Every other rule still applies, and the WAV header must account for the
whole file in place of the registry's frame count.
"""

import inspect

import numpy as np
import soundfile as sf

import scarecrow.native_runtime.audio_compaction_trigger as trigger
from scarecrow.session.audio_compaction import compact_recording
from tests.test_audio_compaction import _make_session


def _registry_less(tmp_path, **kwargs):
    """A synthetic finished recording with no archive registry at all."""
    session = _make_session(tmp_path, **kwargs)
    (session / "archive_spans.json").unlink()
    return session


def test_missing_registry_is_skipped_by_default(tmp_path):
    session = _registry_less(tmp_path)

    result = compact_recording(session)

    assert result.compacted == ()
    assert result.skipped == {"audio": "registry unavailable"}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()


def test_opt_in_compacts_a_registry_less_recording_sample_exactly(tmp_path):
    session = _registry_less(tmp_path, frames=4000, channels=2)
    original = sf.read(session / "audio.wav", dtype="int16", always_2d=True)[0]

    result = compact_recording(session, allow_missing_registry=True)

    assert result.compacted == ("audio",)
    assert result.problems == {}
    assert not (session / "audio.wav").exists()
    decoded = sf.read(session / "audio.flac", dtype="int16", always_2d=True)[0]
    assert np.array_equal(decoded, original)
    assert (session / "audio_compaction.json").exists()
    assert not (session / ".audio-compaction").exists()


def test_opt_in_still_refuses_a_damaged_registry(tmp_path):
    session = _make_session(tmp_path)
    (session / "archive_spans.json").write_text("{not json")

    result = compact_recording(session, allow_missing_registry=True)

    assert result.skipped == {"audio": "registry unavailable"}
    assert (session / "audio.wav").exists()


def test_opt_in_still_uses_a_present_registry(tmp_path):
    session = _make_session(tmp_path, frames=300)
    wav = session / "audio.wav"
    data = np.zeros((500, 1), dtype=np.int16)
    sf.write(wav, data, 16000, format="WAV", subtype="PCM_16")

    result = compact_recording(session, allow_missing_registry=True)

    # The registry no longer matches its audio, so it is refused, not bypassed.
    assert result.compacted == ()
    assert result.skipped == {"audio": "registry unavailable"}
    assert wav.exists()


def test_opt_in_keeps_a_wav_whose_header_does_not_cover_the_file(tmp_path):
    session = _registry_less(tmp_path)
    wav = session / "audio.wav"
    with open(wav, "ab") as handle:
        handle.write(b"\x01\x00" * 8192)

    result = compact_recording(session, allow_missing_registry=True)

    assert result.compacted == ()
    assert result.skipped == {"audio": "wav size does not match its header"}
    assert wav.exists()
    assert not (session / "audio.flac").exists()


def test_opt_in_still_honors_lifecycle_markers(tmp_path):
    session = _registry_less(tmp_path)
    (session / ".active").touch()

    result = compact_recording(session, allow_missing_registry=True)

    assert result.skipped == {"audio": "marker .active"}
    assert (session / "audio.wav").exists()


def test_automatic_paths_never_opt_in():
    parameter = inspect.signature(compact_recording).parameters[
        "allow_missing_registry"
    ]

    assert parameter.default is False
    assert "allow_missing_registry" not in inspect.getsource(trigger)


def test_opt_in_keeps_a_wav_with_a_short_undeclared_pcm_tail(tmp_path):
    session = _registry_less(tmp_path, frames=300)
    wav = session / "audio.wav"
    with open(wav, "ab") as handle:
        handle.write(b"\x01\x00" * 100)

    result = compact_recording(session, allow_missing_registry=True)

    assert result.skipped == {"audio": "wav size does not match its header"}
    assert wav.exists()
    assert not (session / "audio.flac").exists()


def test_opt_in_keeps_a_wav_whose_data_length_is_stale(tmp_path):
    session = _registry_less(tmp_path, frames=400)
    wav = session / "audio.wav"
    raw = bytearray(wav.read_bytes())
    at = raw.index(b"data") + 4
    raw[at : at + 4] = (300 * 2).to_bytes(4, "little")
    wav.write_bytes(bytes(raw))
    assert sf.info(wav).frames == 300

    result = compact_recording(session, allow_missing_registry=True)

    assert result.compacted == ()
    assert result.skipped == {"audio": "wav size does not match its header"}
    assert wav.exists()


def test_opt_in_sees_a_root_registry_behind_a_stray_state_directory(tmp_path):
    session = _make_session(tmp_path)
    (session / ".scarecrow").mkdir()

    result = compact_recording(session, allow_missing_registry=True)

    assert result.compacted == ()
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
