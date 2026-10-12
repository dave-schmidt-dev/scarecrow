"""Bounded punctuation-only windows, exact-token grammar and display cache.

Raw transcript text is never rewritten. Each cache window carries every source
identity/text/speaker binding so a human edit or regroup invalidates it atomically.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
from collections import OrderedDict

from scarecrow.live_summary_requests import Request, StructuralError

log = logging.getLogger(__name__)
MAX_WINDOW_BYTES = 4096
MAX_WINDOW_LINES = 16
MAX_WINDOW_TOKENS = 160
MAX_CACHE_BYTES = 128 * 1024
MAX_CACHE_WINDOWS = 128
MAX_ATTEMPTS = 3
FORMAT_INTERVAL = 2.0
SYSTEM = (
    "Add sentence punctuation and capitalization only. Preserve every word, "
    "number and token in order. Return only the constrained JSON text object. "
    "Do not correct disfluencies or grammar."
)
EDGE = '.,!?;:()[]"'
ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def ascii_case(token: str) -> str:
    """Fold ASCII capitals only; retain every non-ASCII code point exactly."""
    return token.translate(ASCII_LOWER)


def core(token: str) -> str:
    """Keep apostrophes, signs, percentages and decimal numeric boundaries."""
    result = token.strip(EDGE)
    if re.search(r"\d", token):
        # A leading decimal point is numeric evidence, even without an integer.
        result = token.lstrip('!?;:()[]"').rstrip('.,!?;:()[]"')
    return ascii_case(result)


def validate_text(raw: str, formatted: str) -> bool:
    """Reject insertions/deletions, lexical/numeric/internal punctuation changes."""
    before, after = raw.split(), formatted.split()
    return (
        bool(before)
        and len(before) == len(after)
        and all(
            core(a) == core(b) and bool(core(a))
            for a, b in zip(before, after, strict=True)
        )
    )


def exact_grammar(raw: str) -> str:
    """GBNF permits only case variants and allowlisted edge punctuation per token."""
    rules = [
        'root ::= "{\\"text\\":\\"" '
        + ' " " '.join(f"t{i}" for i, _ in enumerate(raw.split()))
        + ' "\\"}"'
    ]
    for i, token in enumerate(raw.split()):
        variants = sorted(
            variant
            for variant in {
                token,
                ascii_case(token),
                token.translate(ASCII_UPPER),
                token[:1].translate(ASCII_UPPER) + token[1:],
            }
            if ascii_case(variant) == ascii_case(token)
        )
        literals = []
        for variant in variants:
            # Encode content for a JSON string, then encode that as a GBNF literal.
            escaped = json.dumps(variant, ensure_ascii=False)[1:-1]
            literals.append(json.dumps(escaped, ensure_ascii=False))
        rules.append(f"t{i} ::= prefix ({' | '.join(literals)}) suffix")

    def edge_rule(name, values):
        return (
            name
            + " ::= "
            + " | ".join(json.dumps(json.dumps(value)[1:-1]) for value in values)
        )

    rules.extend(
        [
            edge_rule("prefix", ["", '"', "(", "["]),
            edge_rule("suffix", ["", ".", ",", "!", "?", ";", ":", '"', ")", "]"]),
        ]
    )
    return "\n".join(rules)


def windows(lines, speakers, parents):
    """Partition canonical ongoing same-speaker runs without splitting tokens."""
    result, current, used, tokens = [], [], 0, 0

    def finish():
        if current:
            members = [
                dict(
                    entry_id=line.entry_id,
                    parent_id=parents.get(line.entry_id, line.entry_id),
                    source=line.source,
                    speaker_id=speakers.get(line.entry_id, f"ls:{line.source}"),
                    raw=line.text,
                )
                for line in current
            ]
            fingerprint = hashlib.sha256(
                json.dumps(
                    members, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
            result.append(dict(window_id=fingerprint, members=members))

    for line in lines:
        cost, count = len(line.text.encode()), len(line.text.split())
        sid = speakers.get(line.entry_id, f"ls:{line.source}")
        if current and (
            len(current) >= MAX_WINDOW_LINES
            or used + cost > MAX_WINDOW_BYTES
            or tokens + count > MAX_WINDOW_TOKENS
            or line.source != current[-1].source
            or sid != speakers.get(current[-1].entry_id, f"ls:{current[-1].source}")
        ):
            finish()
            current, used, tokens = [], 0, 0
        current.append(line)
        used += cost
        tokens += count
        if cost > MAX_WINDOW_BYTES or count > MAX_WINDOW_TOKENS:
            finish()
            current, used, tokens = [], 0, 0
    finish()
    return result


def parse_format(raw, window, metadata=None):
    """Validate exact JSON and map accepted whitespace tokens to original entries."""
    if (
        not isinstance(raw, str)
        or len(raw.encode()) > MAX_WINDOW_BYTES * 3
        or (metadata or {}).get("finish_reason") == "length"
    ):
        return None
    try:
        pairs = json.loads(raw, object_pairs_hook=lambda pairs: pairs)
        if (
            not isinstance(pairs, list)
            or len(pairs) != 1
            or pairs[0][0] != "text"
            or not isinstance(pairs[0][1], str)
        ):
            return None
        text = pairs[0][1]
    except (ValueError, TypeError, IndexError):
        return None
    source = " ".join(member["raw"] for member in window["members"])
    if not validate_text(source, text):
        return None
    tokens, offset, texts = text.split(), 0, []
    for member in window["members"]:
        count = len(member["raw"].split())
        texts.append(" ".join(tokens[offset : offset + count]))
        offset += count
    return {**window, "texts": texts}


class LiveTranscriptFormatMixin:
    """Fair independent formatting jobs on the summary scheduler's one child."""

    def _reset_format(self):
        self._session_epoch = getattr(self, "_session_epoch", 0) + 1
        self._format_input_revision = 0
        self._format_windows_revision = -1
        self._format_window_list = []
        self._format_current_ids = set()
        self._format_recent_ids = set()
        self._format_cache = OrderedDict()
        self._format_attempts = {}
        self._format_next = 0.0
        self._format_sequence = 0
        self._format_slot = False
        self._format_warnings = set()
        self._format_unavailable = False
        self._format_transport_failures = 0
        self._job_kind = None
        self._job_id = 0

    def _begin_format_cache(self):
        """Continue the per-recording sequence across runtime restarts, not content."""
        if self._format_emit is None:
            return
        path = self._session_dir / "live_transcript_format.json"
        try:
            with path.open("rb") as handle:
                data = json.loads(handle.read(MAX_CACHE_BYTES + 8192))
            sequence = data.get("sequence")
            if (
                data.get("session_id") == str(self._session_dir)
                and type(sequence) is int
                and 0 <= sequence < 2**53
            ):
                self._format_sequence = sequence
        except (OSError, ValueError, AttributeError):
            pass
        self._format_sequence += 1
        try:
            self._save_format_cache()
        except OSError:
            self._format_warnings.add("transcript_format_unavailable")
            log.warning("Transcript format cache write unavailable")
        try:
            self._format_emit(self.format_snapshot())
        except Exception:
            log.warning(
                "Initial transcript format emit failed; summary startup continues",
                exc_info=True,
            )

    def _invalidate_format_windows(self):
        """Advance an explicit revision when a transcript/projection/journal changes."""
        self._format_input_revision += 1

    def _format_windows(self):
        if self._format_windows_revision != self._format_input_revision:
            self._format_window_list = windows(
                self._all_lines,
                self._projection_speakers
                if self._document_provider
                else self._speaker_ids(),
                self._projection_parents,
            )
            self._format_current_ids = {
                w["window_id"] for w in self._format_window_list
            }
            self._format_recent_ids = {
                w["window_id"]
                for w in self._format_window_list[-MAX_CACHE_WINDOWS * 2 :]
            }
            self._format_windows_revision = self._format_input_revision
        return self._format_window_list

    def _format_candidate(self):
        if (
            self._format_emit is None
            or not self._projection_ready
            or self._format_unavailable
            or self._clock() < self._format_next
        ):
            return None
        current = self._format_windows()[-MAX_CACHE_WINDOWS * 2 :]
        for window in current:
            key = window["window_id"]
            if (
                key not in self._format_cache
                and self._format_attempts.get(key, 0) < MAX_ATTEMPTS
            ):
                return window
        return None

    def _format_reconcile(self):
        """Invalidate changed windows and independently bound fingerprints."""
        if self._format_emit is None or not self._projection_ready:
            return
        self._format_windows()
        current = self._format_current_ids
        recent = self._format_recent_ids
        removed = [key for key in self._format_cache if key not in current]
        for key in removed:
            self._format_cache.pop(key, None)
        self._format_attempts = {
            k: v for k, v in self._format_attempts.items() if k in recent
        }
        if removed:
            self._emit_format([], removed)

    def _emit_format(self, added, removed=()):
        self._format_sequence += 1
        payload = dict(
            session_id=str(self._session_dir),
            sequence=self._format_sequence,
            snapshot=False,
            windows=added,
            removed=list(removed),
            warnings=sorted(self._format_warnings),
        )
        try:
            self._save_format_cache()
        except OSError:
            self._format_warnings.add("transcript_format_unavailable")
            payload["warnings"] = sorted(self._format_warnings)
            log.warning("Transcript format cache write unavailable")
        try:
            self._format_emit(payload)
        except Exception:
            log.warning("Transcript format emit failed", exc_info=True)

    def format_snapshot(self):
        """Bounded reconnect cache, separate from summary activity/history."""
        with self._lock:
            return dict(
                session_id=str(self._session_dir),
                sequence=self._format_sequence,
                snapshot=True,
                windows=list(self._format_cache.values()),
                removed=[],
                warnings=sorted(self._format_warnings),
            )

    def _save_format_cache(self):
        import os
        import tempfile
        from pathlib import Path

        if self._session_dir is None:
            return
        fd, name = tempfile.mkstemp(dir=self._session_dir, prefix=".transcript-format-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    self.format_snapshot(),
                    handle,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, Path(self._session_dir) / "live_transcript_format.json")
        finally:
            with contextlib.suppress(OSError):
                os.unlink(name)

    def _start_format(self, window):
        import threading

        self._in_flight = True
        self._generation += 1
        self._job_id += 1
        self._job_kind = "format"
        generation, epoch, job = self._generation, self._session_epoch, self._job_id
        self._format_slot = False
        self._set_activity("preparing", reason="transcript_punctuation")
        self._worker = threading.Thread(
            target=self._execute_format,
            args=(window, generation, epoch, job),
            daemon=True,
        )
        self._worker.start()

    def _accept_format(self, parsed):
        """Store one validated window, evicting whole old windows on full size."""
        key = parsed["window_id"]
        self._format_attempts[key] = MAX_ATTEMPTS
        self._format_cache[key] = parsed
        removed = []
        while (
            len(self._format_cache) > MAX_CACHE_WINDOWS
            or len(
                json.dumps(
                    list(self._format_cache.values()), ensure_ascii=False
                ).encode()
            )
            > MAX_CACHE_BYTES
        ):
            removed.append(self._format_cache.popitem(last=False)[0])
        if not any(
            v > 0 and k not in self._format_cache
            for k, v in self._format_attempts.items()
        ):
            self._format_warnings.discard("transcript_format_unavailable")
        self._emit_format([parsed], removed)

    def _execute_format(self, window, generation, epoch, job):
        with self._lock:
            started, suspended = self._clock(), self._suspended_now()
        key = window["window_id"]
        source = " ".join(m["raw"] for m in window["members"])
        too_large = (
            len(source.encode()) > MAX_WINDOW_BYTES
            or len(source.split()) > MAX_WINDOW_TOKENS
        )
        outcome, raw, child = "content", None, None
        try:
            if not too_large:
                request = Request(
                    SYSTEM,
                    source,
                    {},
                    max_tokens=1024,
                    kind="format",
                    grammar=exact_grammar(source),
                )
                raw, outcome, child = self._exchange(request, generation)
            parsed = parse_format(
                raw, window, getattr(child, "last_completion_metadata", {})
            )
            with self._lock:
                if (
                    epoch != self._session_epoch
                    or job != self._job_id
                    or self._job_kind != "format"
                    or not self._valid_generation(generation)
                ):
                    return
                self._format_windows()
                if not self._projection_ready or key not in self._format_current_ids:
                    return
                if outcome == "deferred":
                    return  # STT suspension/transport deferral is not poison content.
                if outcome == "structural":
                    self._format_unavailable = True
                if parsed is None:
                    self._format_attempts[key] = self._format_attempts.get(key, 0) + 1
                    self._format_warnings.add("transcript_format_unavailable")
                    self._emit_format([])
                    log.warning(
                        "Transcript punctuation rejected: attempt=%s oversized=%s",
                        self._format_attempts[key],
                        too_large,
                    )
                    return
                self._accept_format(parsed)
        except StructuralError:
            with self._lock:
                self._format_unavailable = True
                self._format_warnings.add("transcript_format_unavailable")
                self._emit_format([])
        except Exception:
            log.warning("Transcript format job failed", exc_info=True)
        finally:
            with self._lock:
                if (
                    epoch == self._session_epoch
                    and job == self._job_id
                    and self._job_kind == "format"
                ):
                    active = max(
                        0.0,
                        self._clock() - started - (self._suspended_now() - suspended),
                    )
                    self._format_next = self._clock() + max(FORMAT_INTERVAL, 2 * active)
                    self._set_activity(None)
                    self._in_flight = self._abandoned_current = False
                    self._abandoned_generation = 0
                    self._job_kind = None
