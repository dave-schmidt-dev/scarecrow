"""Once-only microphone stream closure, separate from WAV writer proof."""

from __future__ import annotations


class RecorderStreamClosure:
    """Retain the exact stream and first error when hardware closure fails."""

    def _check_stream_failure(self) -> None:
        if self._stream_error is not None:
            raise self._stream_error

    def _close_stream(self) -> Exception | None:
        if self._stream_error is not None or self._stream is None:
            return self._stream_error
        stream = self._stream
        error = None
        try:
            stream.stop()
        except Exception as exc:
            error = exc
        try:
            stream.close()
        except Exception as exc:
            if error is None:
                error = exc
            else:
                error.add_note(f"Independent input stream close failed: {exc!r}")
        self._stream_error = error
        if error is None:
            self._stream = None
        return error
