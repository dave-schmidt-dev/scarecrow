"""Frozen request values and bounded, durable call journaling on this worker."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import fsync_directory, full_fsync

MAX_VALUE_BYTES = 8 * 1024 * 1024
MAX_JOURNAL_BYTES = 64 * 1024 * 1024


def canonical(value: object, *, limit: int | None = MAX_VALUE_BYTES) -> bytes:
    """Serialize detached finite JSON with a hard capacity bound.

    ``limit=None`` is only for in-memory values rebuilt from an admission that
    was itself bounded when stored (identity digests and exactness checks).
    """
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if limit is not None and len(raw) > limit:
        raise ValueError("value_capacity")
    return raw


def digest(raw: bytes) -> str:
    """Return the full content identity."""
    return hashlib.sha256(raw).hexdigest()


def safe_id(value: str) -> str:
    """Validate a bounded single path component."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 128
        or not all(c.isascii() and (c.isalnum() or c in "_-") for c in value)
    ):
        raise ValueError("invalid_identity")
    return value


@dataclass(frozen=True, slots=True)
class FrozenRequest:
    """Immutable canonical actual call payload, including admitted identity."""

    canonical_json: bytes

    def __post_init__(self):
        if type(self.canonical_json) is not bytes:
            raise ValueError("immutable_bytes_required")
        if canonical(json.loads(self.canonical_json)) != self.canonical_json:
            raise ValueError("noncanonical_request")

    @property
    def sha256(self) -> str:
        return digest(self.canonical_json)

    def to_dict(self) -> dict:
        """Return detached request values."""
        return json.loads(self.canonical_json)


class RequestJournal:
    """Append only, fsync-before-call journal; corrupt tails fail closed.

    Capacity exhaustion never removes earlier evidence. Each record is one
    canonical JSON line; advisory locking serializes cooperating local writers.
    """

    def __init__(self, path: Path):
        self.path = Path(path)

    def append(self, value: dict, *, require_empty: bool = False) -> None:
        """Durably append one bounded record without following symlinks."""
        raw = canonical(value) + b"\n"
        fd = os.open(
            self.path, os.O_CREAT | os.O_APPEND | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("invalid_journal")
            previous = os.read(fd, MAX_JOURNAL_BYTES + 1)
            self._decode(previous)
            if require_empty and previous:
                raise ValueError("admission_already_started")
            if len(previous) + len(raw) > MAX_JOURNAL_BYTES:
                raise ValueError("journal_capacity")
            view = memoryview(raw)
            while view:
                count = os.write(fd, view)
                if count <= 0:
                    raise OSError("journal_write")
                view = view[count:]
            # Once per model call, so the drive-cache flush costs nothing visible.
            full_fsync(fd)
        finally:
            os.close(fd)
        fsync_directory(self.path.parent)

    @staticmethod
    def _decode(raw: bytes) -> list[dict]:
        if len(raw) > MAX_JOURNAL_BYTES or (raw and not raw.endswith(b"\n")):
            raise ValueError("incomplete_journal")
        return [json.loads(line) for line in raw.splitlines()]

    def read(self) -> list[dict]:
        """Read evidence without invoking models or other side effects."""
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("invalid_journal")
            return self._decode(os.read(fd, MAX_JOURNAL_BYTES + 1))
        finally:
            os.close(fd)


_call_binding: ContextVar[tuple | None] = ContextVar("summary_call", default=None)


@contextmanager
def bind_request_journal(journal: RequestJournal, identity: dict, phase: str):
    """Scope exact-call capture to the existing worker, with detached identity."""
    token = _call_binding.set((journal, canonical(identity), phase))
    try:
        yield
    finally:
        _call_binding.reset(token)


def current_request_binding() -> dict | None:
    """Return this worker's call binding as a detached value a child can rebind."""
    binding = _call_binding.get()
    if binding is None:
        return None
    journal, identity, phase = binding
    return {"path": str(journal.path), "identity": json.loads(identity), "phase": phase}


def journaled_completion(llm, *, asset_path: Path, ctx_size: int, **kwargs):
    """Capture the exact kwargs before the actual initial or retry GGUF call."""
    binding = _call_binding.get()
    if binding is None:
        return llm.create_chat_completion(**kwargs)
    journal, identity, phase = binding
    admitted_identity = json.loads(identity)
    if admitted_identity.get("citation_contract") is not None:
        from scarecrow.rich_transcript.source_plan import MAX_TOTAL_CALLS

        try:
            prior_records = journal.read()
        except FileNotFoundError:
            prior_records = []
        previous = [r["request"] for r in prior_records if r["kind"] == "request"]
        # Structured plans reserve one call per phase, including an uncited
        # continuation. The ordinary backend's forced-prefix retry must not
        # silently increase the admitted 31-call bound or salvage citations.
        if len(previous) >= MAX_TOTAL_CALLS or any(
            r["phase"] == phase for r in previous
        ):
            raise ValueError("citation_call_capacity")
    request = FrozenRequest(
        canonical(
            {
                "identity": json.loads(identity),
                "phase": phase,
                "asset_path": str(asset_path),
                "context_budget": ctx_size,
                "kwargs": kwargs,
            }
        )
    )
    journal.append(
        {"kind": "request", "digest": request.sha256, "request": request.to_dict()}
    )
    try:
        response = llm.create_chat_completion(**json.loads(canonical(kwargs)))
    except Exception as exc:
        journal.append(
            {
                "kind": "call_failed",
                "request_digest": request.sha256,
                "code": "completion_failed",
                "exception_digest": digest(str(exc).encode()),
            }
        )
        raise RuntimeError("completion_failed") from None
    finish_reason = None
    with contextlib.suppress(AttributeError, IndexError, KeyError, TypeError):
        finish_reason = response["choices"][0].get("finish_reason")
    journal.append(
        {
            "kind": "call_completed",
            "request_digest": request.sha256,
            "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
        }
    )
    return response


def validate_call_evidence(
    records: list[dict], *, job: dict, context_budget: int, citation_contract=None
) -> str:
    """Verify actual call records against admitted asset/settings before publication."""
    requests = [record for record in records if record["kind"] == "request"]
    if not requests:
        # Synthetic/non-GGUF owners expose only their actual generate arguments.
        # This evidence never claims a llama completion or sampling invocation.
        requests = [r for r in records if r["kind"] == "owner_request"]
        if not requests:
            raise ValueError("missing_call_evidence")
        for record in requests:
            request = record["request"]
            if (
                digest(canonical(request)) != record["digest"]
                or request["identity"]["job"] != job
                or request["context_budget"] != context_budget
            ):
                raise ValueError("owner_identity_mismatch")
            contract = request["identity"].get("citation_contract")
            if contract is not None and contract != citation_contract:
                raise ValueError("unadmitted_citation_schema")
        return digest(canonical([r["digest"] for r in requests]))
    if citation_contract is not None and citation_contract.get("requests"):
        from scarecrow.rich_transcript.source_plan import MAX_TOTAL_CALLS

        structured = [
            r
            for r in requests
            if r["request"]["identity"].get("citation_contract") is not None
        ]
        phases = [r["request"]["phase"] for r in structured]
        if len(structured) > MAX_TOTAL_CALLS or len(set(phases)) != len(phases):
            raise ValueError("citation_call_capacity")
    settings = job["generation"]
    for record in requests:
        request = record["request"]
        kwargs = request["kwargs"]
        messages = kwargs["messages"]
        retry = len(messages) == 3
        expected = {
            "max_tokens": settings["output_budget"],
            "temperature": settings["retry_temperature" if retry else "temperature"],
            "repeat_penalty": settings["repeat_penalty"],
            "top_k": settings["top_k"],
            "top_p": settings["top_p"],
        }
        for key in ("presence_penalty", "min_p"):
            if settings.get(key, 0):
                expected[key] = settings[key]
        contract = request["identity"].get("citation_contract")
        if "response_format" in kwargs:
            from scarecrow.rich_transcript.source_prompts import MODE, response_schema

            if (
                contract is None
                or contract != citation_contract
                or contract.get("mode") != MODE
                or contract.get("schema") != response_schema()
                or retry
            ):
                raise ValueError("unadmitted_citation_schema")
            expected["response_format"] = {
                "type": "json_object",
                "schema": contract["schema"],
            }
        if (
            digest(canonical(request)) != record["digest"]
            or request["asset_path"] != job["selection"]["asset"]["path"]
            or request["context_budget"] != context_budget
            or request["identity"]["job"] != job
            or set(kwargs) != {*expected, "messages"}
            or any(
                isinstance(kwargs[key], bool) or kwargs[key] != value
                for key, value in expected.items()
            )
            or len(messages) not in (2, 3)
            or [message["role"] for message in messages[:2]] != ["system", "user"]
            or (
                retry
                and messages[-1] != {"role": "assistant", "content": "## Summary\n\n"}
            )
        ):
            raise ValueError("call_identity_mismatch")
    return digest(canonical([record["digest"] for record in requests]))
