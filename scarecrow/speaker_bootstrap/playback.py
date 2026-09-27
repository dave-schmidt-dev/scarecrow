"""Audio snippet playback for the interactive labeler."""

from __future__ import annotations

import os
import select
import shutil
import subprocess
import sys
from pathlib import Path

from scarecrow.session import resolve_audio_path

from .discovery import log

# ---------------------------------------------------------------------------
# Label session — snippet playback (V13)
# ---------------------------------------------------------------------------


def _wait_for_stop_or_done(proc: subprocess.Popen) -> None:
    """Wait for *proc* to exit, or for Enter on a tty to terminate it early.

    On non-tty stdin (tests, headless runs), behaves like :meth:`Popen.wait`.
    On a tty, polls :func:`select.select` so the user can press Enter (or
    type any line) to cut playback short; the buffered line is consumed so
    it does not leak into the next ``input()`` call.
    """
    import contextlib

    if not sys.stdin.isatty():
        proc.wait()
        return
    try:
        while proc.poll() is None:
            ready, _, _ = select.select([sys.stdin], [], [], 0.1)
            if ready:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                # Drain the line the user typed so it doesn't bleed into the
                # next input_fn() prompt as a stale name/decision.
                with contextlib.suppress(Exception):
                    sys.stdin.readline()
                return
    except Exception:
        # Best-effort: never let playback bookkeeping break the labeler loop.
        with contextlib.suppress(Exception):
            proc.terminate()


def _default_play_fn(audio_path: Path, start: float, duration: float) -> None:
    """Play an audio snippet via ffplay (or soundfile+afplay fallback).

    Playback runs in a background process; pressing Enter on a tty stops it
    early. On non-tty stdin the function blocks until playback completes,
    preserving prior behavior for tests and headless runs.

    Args:
        audio_path: Path to the audio file.
        start: Start time in seconds (within the audio file).
        duration: Duration to play in seconds.
    """
    if shutil.which("ffplay"):
        try:
            proc = subprocess.Popen(
                [
                    "ffplay",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nodisp",
                    "-autoexit",
                    "-ss",
                    str(start),
                    "-t",
                    str(duration),
                    str(audio_path),
                ],
                stdin=subprocess.DEVNULL,
            )
        except Exception as exc:
            log.warning("ffplay launch failed: %s", exc)
            print(f"  Playback failed: {exc}")
            return
        if sys.stdin.isatty():
            print("  (playing — press Enter to stop)")
        _wait_for_stop_or_done(proc)
        return

    # Soundfile + afplay fallback
    try:
        import tempfile

        import soundfile as sf

        info = sf.info(str(audio_path))
        sr = info.samplerate
        start_frame = int(start * sr)
        n_frames = int(duration * sr)
        data, sr_actual = sf.read(
            str(audio_path),
            start=start_frame,
            frames=n_frames,
            dtype="float32",
        )
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_path = tmp.name
        sf.write(tmp_path, data, sr_actual)
        try:
            proc = subprocess.Popen(
                ["afplay", tmp_path],
                stdin=subprocess.DEVNULL,
            )
            if sys.stdin.isatty():
                print("  (playing — press Enter to stop)")
            _wait_for_stop_or_done(proc)
        finally:
            import contextlib

            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
    except Exception as exc:
        log.warning("afplay fallback failed: %s", exc)
        print(f"  Playback failed: {exc}")


# ---------------------------------------------------------------------------
# Label session — audio path resolver (for snippet playback)
# ---------------------------------------------------------------------------


def _audio_path_for_channel(session_dir: Path, channel: str, seg: int) -> Path | None:
    """Return the audio file for *channel*/*seg*, preferring FLAC.

    Args:
        session_dir: Session directory.
        channel: ``"sys"`` or ``"mic"``.
        seg: Segment number (1-based).

    Returns:
        Resolved :class:`~pathlib.Path` if found, otherwise ``None``.
    """
    return resolve_audio_path(session_dir, channel, seg)
