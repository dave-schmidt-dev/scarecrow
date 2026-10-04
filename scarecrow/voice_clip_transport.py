"""Bounded in-memory PCM pages and deterministic cursors, without runtime wiring.

Cursors identify content and position, not authorization. JSON/base64 framing
is local to this domain and does not import or change the native bridge.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict, dataclass

from scarecrow.voice_excerpt_audio import (
    CanonicalPCM,
    PCMError,
    PCMMetadata,
    require_integer,
)

MAX_PAGE_BYTES = 65536
MAX_FRAME_BYTES = 262144
TRANSPORT_SPEC = "scarecrow.pcm_pages.v1"


class PageError(ValueError):
    """A page, cursor, or page sequence violates the transport contract."""


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


@dataclass(frozen=True)
class PageManifest:
    """Bind PCM identity and the deterministic frame-aligned page partition."""

    pcm: PCMMetadata
    page_bytes: int = MAX_PAGE_BYTES
    spec: str = TRANSPORT_SPEC
    request_id: str = ""
    source_digest: str = ""
    snapshot_digest: str = ""
    request_digest: str = ""

    def __post_init__(self) -> None:
        bindings = (self.source_digest, self.snapshot_digest, self.request_digest)
        if not all(isinstance(v, str) for v in (self.request_id, *bindings)):
            raise PageError("request binding fields must be strings")
        if (self.request_id or any(bindings)) and (
            not isinstance(self.request_id, str)
            or not 0 < len(self.request_id) <= 128
            or any(
                not isinstance(v, str)
                or len(v) != 64
                or any(c not in "0123456789abcdef" for c in v)
                for v in bindings
            )
        ):
            raise PageError("invalid request/source/snapshot digest binding")
        require_integer(self.page_bytes, "page_bytes", 1)
        if self.spec != TRANSPORT_SPEC:
            raise PageError("unsupported transport spec")
        if (
            self.page_bytes > MAX_PAGE_BYTES
            or self.page_bytes % self.pcm.bytes_per_frame
        ):
            raise PageError("page size must be bounded and aligned to complete frames")

    @property
    def identity(self) -> str:
        """Digest all PCM metadata and partition settings, without PCM payload."""
        return hashlib.sha256(_json_bytes(asdict(self))).hexdigest()

    def cursor(self, offset: int) -> str:
        """Return the deterministic cursor for a page boundary or end boundary."""
        require_integer(offset, "offset")
        if offset > self.pcm.total_bytes or (
            offset != self.pcm.total_bytes and offset % self.page_bytes
        ):
            raise PageError("offset is not a page boundary")
        return hashlib.sha256(f"{self.identity}:{offset}".encode("ascii")).hexdigest()


@dataclass(frozen=True)
class PCMPage:
    """One immutable page bound to a manifest, order, offsets, and payload digest."""

    manifest_id: str
    index: int
    offset: int
    data: bytes
    sha256: str
    cursor: str
    next_cursor: str

    def encode(self) -> bytes:
        """Encode a domain page as bounded JSON/base64 plus newline."""
        if type(self.data) is not bytes or not 0 < len(self.data) <= MAX_PAGE_BYTES:
            raise PageError("invalid raw page size or payload type")
        value = asdict(self)
        value["data"] = base64.b64encode(self.data).decode("ascii")
        frame = _json_bytes(value) + b"\n"
        if len(frame) >= MAX_FRAME_BYTES:
            raise PageError("encoded page must be strictly below frame limit")
        return frame


class PCMPageProducer:
    """Serve bounded pages from a verified immutable PCM buffer in memory."""

    def __init__(
        self,
        pcm: CanonicalPCM,
        *,
        page_bytes: int = MAX_PAGE_BYTES,
        request_id: str = "",
        source_digest: str = "",
        snapshot_digest: str = "",
        request_digest: str = "",
    ) -> None:
        self.manifest = PageManifest(
            pcm.metadata,
            page_bytes,
            request_id=request_id,
            source_digest=source_digest,
            snapshot_digest=snapshot_digest,
            request_digest=request_digest,
        )
        self._data = pcm.data

    def page(self, offset: int = 0, *, cursor: str | None = None) -> PCMPage:
        """Return a deterministic page at an explicit partition boundary."""
        expected = self.manifest.cursor(offset)
        if offset == len(self._data):
            raise PageError("end cursor has no page")
        if cursor is not None and cursor != expected:
            raise PageError("cursor does not match manifest and offset")
        end = min(offset + self.manifest.page_bytes, len(self._data))
        data = self._data[offset:end]
        return PCMPage(
            manifest_id=self.manifest.identity,
            index=offset // self.manifest.page_bytes,
            offset=offset,
            data=data,
            sha256=hashlib.sha256(data).hexdigest(),
            cursor=expected,
            next_cursor=self.manifest.cursor(end),
        )


class PCMPageAssembler:
    """Accept exactly ordered pages, with bounded allocation and final verification."""

    def __init__(self, manifest: PageManifest) -> None:
        self.manifest = manifest
        self._data = bytearray()
        self._index = 0

    def accept(self, page: PCMPage) -> None:
        """Validate before mutation, including the whole digest on the last page."""
        require_integer(page.index, "index")
        require_integer(page.offset, "offset")
        offset = len(self._data)
        total = self.manifest.pcm.total_bytes
        expected_size = min(self.manifest.page_bytes, total - offset)
        if offset == total:
            raise PageError("duplicate page after completion")
        if page.manifest_id != self.manifest.identity:
            raise PageError("page manifest mismatch")
        if page.offset != offset or page.index != self._index:
            raise PageError("duplicate, skipped, or out-of-order page")
        if type(page.data) is not bytes or len(page.data) != expected_size:
            raise PageError("wrong page size or incomplete frame")
        if len(page.data) % self.manifest.pcm.bytes_per_frame:
            raise PageError("page is not frame aligned")
        if page.cursor != self.manifest.cursor(offset) or (
            page.next_cursor != self.manifest.cursor(offset + expected_size)
        ):
            raise PageError("page cursor mismatch")
        if hashlib.sha256(page.data).hexdigest() != page.sha256:
            raise PageError("page digest mismatch")
        # The final digest check is transactional: a rejected page is retryable.
        if offset + expected_size == total:
            digest = hashlib.sha256(self._data)
            digest.update(page.data)
            if digest.hexdigest() != self.manifest.pcm.sha256:
                raise PageError("whole-buffer digest mismatch")
        self._data.extend(page.data)
        self._index += 1

    def finish(self) -> CanonicalPCM:
        """Return verified PCM only when every page has been accepted."""
        if len(self._data) != self.manifest.pcm.total_bytes:
            raise PageError("incomplete page sequence")
        try:
            return CanonicalPCM(self.manifest.pcm, bytes(self._data))
        except PCMError as exc:
            raise PageError(str(exc)) from exc
