"""Concurrency regressions for aggregate-fed system-audio rotation.

These exercise the T2b.2 ingestion fence with real ``SystemAudioCapture``
writers and the real ``EchoCancelledCapture`` far-frame tee — the bugs they
lock out do not surface under a single-threaded fake, because both depend on
one thread being descheduled between two steps that must be atomic:

* the tee reading ``holder.target`` and then *calling* it, across a rotation
  swap plus the post-swap ``stop()`` of the outgoing writer, and
* an ingestion passing ``_recording`` and then *enqueuing*, across ``stop()``
  signalling the writer to drain and close its ``SoundFile``.

Each far block is tagged with a distinct DC level so frames can be attributed
to a segment individually — conservation and non-duplication are then exact
assertions over tags, not sample counts that a duplicate could satisfy.
"""

from __future__ import annotations

import time
from pathlib import Path
from threading import Event, Thread

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.config import Config
from scarecrow.sys_audio import SystemAudioCapture

SAMPLE_RATE = 48_000
FRAME_SAMPLES = 480
# Tag t is carried as the constant int16 level t * TAG_STEP. A multiple of a
# power of two keeps float32 -> int16 conversion exact, so a tag survives the
# round trip through the archive with no tolerance window.
TAG_STEP = 64


class _TrackedSoundFile:
    """SoundFile proxy that records any write attempted after close().

    ``_write_chunk`` guards on ``self._sound_file is not None``, and the
    writer nulls that attribute when it closes — so a write against a closed
    file is not merely an exception, it is an ordering violation that would
    otherwise leave no trace. This makes it directly assertable.
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self.closed = False
        self.writes_after_close = 0

    def write(self, data) -> None:
        if self.closed:
            self.writes_after_close += 1
            raise RuntimeError("write attempted against a closed SoundFile")
        self._inner.write(data)

    def close(self) -> None:
        self.closed = True
        self._inner.close()


def _capture(path: Path) -> SystemAudioCapture:
    capture = SystemAudioCapture(path, sample_rate=SAMPLE_RATE)
    capture.start()
    return capture


def _track(capture: SystemAudioCapture) -> _TrackedSoundFile:
    """Wrap a freshly started capture's SoundFile; no frames are in flight."""
    tracked = _TrackedSoundFile(capture._sound_file)
    capture._sound_file = tracked
    return tracked


def _tee(holder: FarFrameSinkHolder) -> EchoCancelledCapture:
    """A real AEC with one explicitly admitted synthetic callback path.

    ``start()`` is deliberately not called: these hardware-free unit cases
    exercise callback admission and the real far-frame tee without an
    aggregate, stream, or APM. The fixture explicitly admits this synthetic
    callback under the same condition used by ``start()`` after stream open.
    """
    aec = EchoCancelledCapture(cfg=Config(), far_sink_holder=holder)
    aec._mic_channels = 1
    with aec._callback_condition:
        aec._callback_admission = True
    return aec


def _far_signal(tag: int) -> np.ndarray:
    return np.full(FRAME_SAMPLES, tag * TAG_STEP / 32768.0, dtype=np.float32)


def _aggregate_block(tag: int) -> np.ndarray:
    """One aggregate callback block: one near channel, two far channels."""
    far = _far_signal(tag)
    return np.column_stack((np.zeros(FRAME_SAMPLES, dtype=np.float32), far, far))


def _tags(path: Path) -> list[int]:
    """Recover the per-block tags a segment actually holds, in order."""
    audio, _rate = sf.read(path, dtype="int16")
    samples = np.asarray(audio).reshape(-1)
    assert samples.size % FRAME_SAMPLES == 0, "segment holds a partial block"
    blocks = samples.reshape(-1, FRAME_SAMPLES)
    assert all(np.all(block == block[0]) for block in blocks), "block was split"
    return [int(block[0]) // TAG_STEP for block in blocks]


def _drain_tags(capture: SystemAudioCapture) -> tuple[list[int], list[float]]:
    """Recover tag and energy parity from a terminal transcription drain."""
    result = capture.drain_buffer_with_energies()
    assert result is not None
    audio, energies = result
    samples = np.rint(audio * 32768.0).astype(np.int16)
    assert samples.size % (FRAME_SAMPLES // 3) == 0
    blocks = samples.reshape(-1, FRAME_SAMPLES // 3)
    assert all(np.all(block == block[0]) for block in blocks)
    return [int(block[0]) // TAG_STEP for block in blocks], energies


def test_holder_rotation_routes_each_block_to_exactly_one_writer(
    tmp_path: Path,
) -> None:
    """Baseline, single-threaded: a swap partitions the stream cleanly."""
    old = _capture(tmp_path / "audio_sys.wav")
    new = _capture(tmp_path / "audio_sys_seg2.wav")
    holder = FarFrameSinkHolder(required=True)
    holder.target = old.ingest_frames
    aec = _tee(holder)
    try:
        for tag in (1, 2, 3):
            aec._callback(_aggregate_block(tag), FRAME_SAMPLES, None, None)
        holder.target = new.ingest_frames
        for tag in (4, 5, 6, 7):
            aec._callback(_aggregate_block(tag), FRAME_SAMPLES, None, None)
    finally:
        old.stop()
        new.stop()

    assert _tags(tmp_path / "audio_sys.wav") == [1, 2, 3]
    assert _tags(tmp_path / "audio_sys_seg2.wav") == [4, 5, 6, 7]
    old_tags, old_energies = _drain_tags(old)
    new_tags, new_energies = _drain_tags(new)
    assert old_tags == [1, 2, 3]
    assert new_tags == [4, 5, 6, 7]
    assert old_energies == pytest.approx([tag * TAG_STEP / 32768 for tag in old_tags])
    assert new_energies == pytest.approx([tag * TAG_STEP / 32768 for tag in new_tags])


def test_rotation_under_live_callbacks_conserves_every_far_frame(
    tmp_path: Path,
) -> None:
    """Swap + post-swap stop() while the tee is firing loses no far frame.

    This is the test the fence exists for. Without the holder serializing
    swaps against deliveries, a tee that has read the outgoing capture's
    ``ingest_frames`` but not yet called it is refused once the rotation
    worker stops that capture — and the replacement never sees the frame
    either, so it lands in neither segment.
    """
    old = _capture(tmp_path / "audio_sys.wav")
    new = _capture(tmp_path / "audio_sys_seg2.wav")
    holder = FarFrameSinkHolder(required=True)
    holder.target = old.ingest_frames
    aec = _tee(holder)

    total_blocks = 120
    swap_point = Event()
    pump_failures: list[BaseException] = []

    def pump() -> None:
        try:
            for tag in range(1, total_blocks + 1):
                aec._callback(_aggregate_block(tag), FRAME_SAMPLES, None, None)
                if tag == 20:
                    swap_point.set()
                time.sleep(0.001)
        except BaseException as exc:  # surfaced to the test
            pump_failures.append(exc)

    pump_thread = Thread(target=pump, name="test-tee-pump")
    pump_thread.start()
    try:
        assert swap_point.wait(timeout=10.0)
        # Loop-side swap, then the worker stops the outgoing writer — the
        # T2b.1 ordering, run here while callbacks are still arriving.
        holder.target = new.ingest_frames
        old.stop()
        pump_thread.join(timeout=30.0)
        assert not pump_thread.is_alive()
    finally:
        old.stop()
        new.stop()

    assert not pump_failures
    first = _tags(tmp_path / "audio_sys.wav")
    second = _tags(tmp_path / "audio_sys_seg2.wav")

    assert old.frames_dropped == 0
    assert new.frames_dropped == 0
    # The swap genuinely split a live stream rather than landing at an edge.
    assert first
    assert second
    # No frame written to both segments...
    assert not set(first) & set(second)
    # ...and none lost between them.
    assert sorted(first + second) == list(range(1, total_blocks + 1))
    assert old.is_durably_closed
    assert new.is_durably_closed


def test_inflight_frame_survives_holder_swap_and_stop(tmp_path: Path) -> None:
    """A frame held mid-delivery lands in exactly one file, never a closed one.

    The delivery is stalled at the writer hand-off — past the ``_recording``
    gate, holding the capture lock — while a rotation tries to swap the holder
    and stop the outgoing capture. The swap must not complete underneath it.
    """
    old = _capture(tmp_path / "audio_sys.wav")
    tracked = _track(old)
    new = _capture(tmp_path / "audio_sys_seg2.wav")
    holder = FarFrameSinkHolder(required=True)
    holder.target = old.ingest_frames
    aec = _tee(holder)

    entered = Event()
    release = Event()
    swapped = Event()
    original_put = old._write_queue.put_nowait

    def gated_put(item) -> None:
        entered.set()
        assert release.wait(timeout=10.0)
        original_put(item)

    old._write_queue.put_nowait = gated_put

    ingest_thread = Thread(
        target=lambda: aec._callback(_aggregate_block(1), FRAME_SAMPLES, None, None),
        name="test-tee-ingest",
    )

    def rotate() -> None:
        holder.target = new.ingest_frames
        swapped.set()
        old.stop()

    rotate_thread = Thread(target=rotate, name="test-tee-rotate")

    try:
        ingest_thread.start()
        assert entered.wait(timeout=10.0)
        rotate_thread.start()
        # The swap cannot land while that frame is mid-delivery: completing it
        # would free the worker to stop the writer out from under the frame.
        assert not swapped.wait(timeout=0.2)
        release.set()
        ingest_thread.join(timeout=10.0)
        rotate_thread.join(timeout=10.0)
        assert not ingest_thread.is_alive()
        assert not rotate_thread.is_alive()
        # Post-rotation callbacks reach the replacement.
        aec._callback(_aggregate_block(2), FRAME_SAMPLES, None, None)
    finally:
        release.set()
        old._write_queue.put_nowait = original_put
        old.stop()
        new.stop()

    assert _tags(tmp_path / "audio_sys.wav") == [1]
    assert _tags(tmp_path / "audio_sys_seg2.wav") == [2]
    assert tracked.closed
    assert tracked.writes_after_close == 0
    assert old.is_durably_closed
    assert not old.disk_write_failed


def test_frame_taken_from_holder_before_a_swap_is_never_lost(
    tmp_path: Path,
) -> None:
    """The AJ-1 repro: stalled between taking the sink and calling it.

    This is the interleaving a read-then-call tee cannot survive — the
    outgoing capture is stopped while the frame is held, so calling it later
    is refused, and the replacement was never offered the frame. It has to
    land in the outgoing segment, which means the swap has to wait.
    """
    old = _capture(tmp_path / "audio_sys.wav")
    tracked = _track(old)
    new = _capture(tmp_path / "audio_sys_seg2.wav")
    holder = FarFrameSinkHolder(required=True)

    entered = Event()
    release = Event()
    swapped = Event()

    def stalled_sink(block: np.ndarray) -> None:
        entered.set()
        assert release.wait(timeout=10.0)
        old.ingest_frames(block)

    holder.target = stalled_sink
    aec = _tee(holder)

    ingest_thread = Thread(
        target=lambda: aec._callback(_aggregate_block(1), FRAME_SAMPLES, None, None),
        name="test-tee-stalled",
    )

    def rotate() -> None:
        holder.target = new.ingest_frames
        swapped.set()
        old.stop()

    rotate_thread = Thread(target=rotate, name="test-tee-rotate")

    try:
        ingest_thread.start()
        assert entered.wait(timeout=10.0)
        rotate_thread.start()
        assert not swapped.wait(timeout=0.2)
        release.set()
        ingest_thread.join(timeout=10.0)
        rotate_thread.join(timeout=10.0)
        assert not ingest_thread.is_alive()
        assert not rotate_thread.is_alive()
    finally:
        release.set()
        old.stop()
        new.stop()

    assert _tags(tmp_path / "audio_sys.wav") == [1]
    assert _tags(tmp_path / "audio_sys_seg2.wav") == []
    assert tracked.writes_after_close == 0
    assert old.is_durably_closed


def test_stop_waits_for_inflight_ingest_before_draining_writer(
    tmp_path: Path,
) -> None:
    """stop() blocks behind an ingestion that already passed the live check."""
    capture = _capture(tmp_path / "audio_sys.wav")
    tracked = _track(capture)

    entered = Event()
    release = Event()
    stopped = Event()
    original_put = capture._write_queue.put_nowait

    def gated_put(item) -> None:
        entered.set()
        assert release.wait(timeout=10.0)
        original_put(item)

    capture._write_queue.put_nowait = gated_put

    ingest_thread = Thread(
        target=lambda: capture.ingest_frames(_far_signal(3)),
        name="test-ingest",
    )
    stop_thread = Thread(
        target=lambda: (capture.stop(), stopped.set()),
        name="test-stop",
    )

    try:
        ingest_thread.start()
        assert entered.wait(timeout=10.0)
        stop_thread.start()
        # stop() must not reach the writer sentinel while this frame is live.
        assert not stopped.wait(timeout=0.2)
        release.set()
        ingest_thread.join(timeout=10.0)
        stop_thread.join(timeout=10.0)
        assert not ingest_thread.is_alive()
        assert not stop_thread.is_alive()
        assert stopped.is_set()
    finally:
        release.set()
        capture._write_queue.put_nowait = original_put
        capture.stop()

    assert _tags(tmp_path / "audio_sys.wav") == [3]
    assert tracked.closed
    assert tracked.writes_after_close == 0
    assert capture.is_durably_closed
    assert not capture.disk_write_failed
