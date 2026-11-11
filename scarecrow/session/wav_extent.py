"""Check that a PCM WAV's header accounts for every byte of its file.

Used by registry-free audio compaction, where no archive registry states
how many frames the writer produced.
"""

from __future__ import annotations

import os

_SAMPLE_BYTES = {"PCM_16": 2, "PCM_24": 3}
_MAX_WAV_CHUNKS = 64


def _wav_data_bytes(path, byte_count: int) -> int | None:
    """Size of the one ``data`` chunk when RIFF chunks tile the whole file.

    None when the file is not a plain RIFF/WAVE whose declared sizes account
    for every byte: a stale length or an unexplained tail is never overhead.
    """
    data_bytes = None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        head = handle.read(12)
        if len(head) != 12 or head[:4] != b"RIFF" or head[8:] != b"WAVE":
            return None
        if int.from_bytes(head[4:8], "little") != byte_count - 8:
            return None
        offset = 12
        for _ in range(_MAX_WAV_CHUNKS):
            if offset == byte_count:
                return data_bytes
            handle.seek(offset)
            header = handle.read(8)
            if len(header) != 8:
                return None
            size = int.from_bytes(header[4:], "little")
            if header[:4] == b"data":
                if data_bytes is not None:
                    return None
                data_bytes = size
            offset += 8 + size + (size & 1)
            if offset > byte_count:
                return None
    return None


def header_covers_file(wav, info, byte_count: int) -> bool:
    """True when the decodable frames are every PCM byte the WAV file holds.

    Stands in for the registry's frame count: a stale header that declares
    fewer frames than the file holds would otherwise drop the audio past it.

    Args:
        wav: Path of the WAV file.
        info: Its ``soundfile.info`` result, subtype ``PCM_16`` or ``PCM_24``.
        byte_count: The file's size in bytes, as hashed.

    Returns:
        False for any unexplained byte, an unsupported subtype, or a read error.
    """
    width = _SAMPLE_BYTES.get(info.subtype)
    if width is None:
        return False
    pcm_bytes = info.frames * info.channels * width
    try:
        return _wav_data_bytes(wav, byte_count) == pcm_bytes
    except OSError:
        return False
