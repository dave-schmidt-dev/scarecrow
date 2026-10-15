"""
Session audio compression mixin (AudioCompressionMixin): WAV-to-FLAC compression for
main and system audio, whole-file and per-segment.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from .audio_layout import log, segment_wav_is_incomplete


class AudioCompressionMixin:
    """
    Session audio compression mixin (AudioCompressionMixin): WAV-to-FLAC compression for
    main and system audio, whole-file and per-segment.
    """

    def _compress_wav_to_flac(
        self, wav_path: Path, flac_path: Path, *, streaming: bool
    ) -> Path | None:
        """Compress *wav_path* to *flac_path*, atomically.

        Writes to a `.tmp` sibling of *flac_path* first, then commits it into
        place with `os.replace` (atomic on POSIX and Windows) before removing
        the WAV. This guarantees that an interruption (Ctrl+C / crash / OSError)
        mid-write can only ever leave a stray `.tmp` file behind — never a
        truncated `.flac` that could shadow a good `.wav` (INV-6). The WAV is
        only unlinked *after* the atomic replace succeeds.

        Set *streaming* for block-wise I/O (large sys-audio files); leave it
        unset for a full in-memory read/write (small mic files).
        """
        import soundfile as sf

        if segment_wav_is_incomplete(wav_path):
            log.warning("Cannot compress an incomplete archive: %s", wav_path.name)
            return None
        tmp_path = flac_path.with_name(flac_path.name + ".tmp")
        try:
            info = sf.info(wav_path)
            if info.subtype not in {"PCM_16", "PCM_24"}:
                raise ValueError("source subtype has no exact FLAC representation")
            if streaming:
                with (
                    sf.SoundFile(wav_path) as src,
                    sf.SoundFile(
                        tmp_path,
                        "w",
                        samplerate=info.samplerate,
                        channels=info.channels,
                        format="FLAC",
                        subtype=info.subtype,
                    ) as dst,
                ):
                    while True:
                        chunk = src.read(frames=65536)
                        if len(chunk) == 0:
                            break
                        dst.write(chunk)
            else:
                data, samplerate = sf.read(wav_path)
                sf.write(
                    tmp_path, data, samplerate, format="FLAC", subtype=info.subtype
                )

            source_info = sf.info(wav_path)
            compressed_info = sf.info(tmp_path)
            if (source_info.frames, source_info.samplerate, source_info.channels) != (
                compressed_info.frames,
                compressed_info.samplerate,
                compressed_info.channels,
            ):
                raise ValueError("lossless conversion extent/format mismatch")
            from .archive_spans import sync_directory

            with tmp_path.open("rb") as handle:
                os.fsync(handle.fileno())
            os.replace(tmp_path, flac_path)
            sync_directory(flac_path.parent)
            with contextlib.suppress(OSError):
                wav_path.unlink()
            log.info("Compressed %s → %s", wav_path.name, flac_path.name)
            return flac_path
        except Exception:
            log.exception("Failed to compress %s to FLAC", wav_path.name)
            return None
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def compress_audio(self) -> Path | None:
        """Compress audio.wav to audio.flac (lossless).

        Returns FLAC path or None on failure.

        Note: reads the entire WAV into memory for compression. For a 2-hour
        session at 48kHz mono, this is ~690 MB. Acceptable on current hardware
        but could be switched to streaming compression if needed.
        """
        wav_path = self.audio_path
        if not wav_path.exists():
            return None

        flac_path = wav_path.with_suffix(".flac")
        return self._compress_wav_to_flac(wav_path, flac_path, streaming=False)

    def compress_sys_audio(self) -> Path | None:
        """Compress audio_sys.wav → audio_sys.flac using streaming read/write.

        The current writer produces mono at the aggregate's rate.  Streaming
        compression preserves that metadata and continues to read legacy
        stereo system-audio sessions without assuming a channel count.
        """
        sys_wav = self.audio_sys_path
        if not sys_wav.exists():
            return None

        sys_flac = sys_wav.with_suffix(".flac")
        return self._compress_wav_to_flac(sys_wav, sys_flac, streaming=True)

    def compress_audio_segment(self, n: int) -> Path | None:
        """Compress audio for segment *n* to FLAC."""
        wav_path = self.audio_path_for_segment(n)
        if not wav_path.exists():
            return None
        if segment_wav_is_incomplete(wav_path):
            log.error(
                "Segment %d audio was not durably closed (.incomplete marker present); "
                "refusing to compress a partial WAV — preserving raw data as .partial",
                n,
            )
            partial = wav_path.with_name(wav_path.name + ".partial")
            with contextlib.suppress(OSError):
                wav_path.replace(partial)
            return None
        flac_path = wav_path.with_suffix(".flac")
        return self._compress_wav_to_flac(wav_path, flac_path, streaming=False)

    def compress_sys_audio_segment(self, n: int) -> Path | None:
        """Compress mono or legacy stereo sys audio segment *n* to FLAC."""
        wav_path = self.audio_sys_path_for_segment(n)
        if not wav_path.exists():
            return None
        if segment_wav_is_incomplete(wav_path):
            log.error(
                "Segment %d audio was not durably closed (.incomplete marker present); "
                "refusing to compress a partial WAV — preserving raw data as .partial",
                n,
            )
            partial = wav_path.with_name(wav_path.name + ".partial")
            with contextlib.suppress(OSError):
                wav_path.replace(partial)
            return None
        flac_path = wav_path.with_suffix(".flac")
        return self._compress_wav_to_flac(wav_path, flac_path, streaming=True)
