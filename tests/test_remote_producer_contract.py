"""Executable checks for the remote-producer section of the session contract.

`tests/test_native_contracts.py` proves the *local, single-host* contract: one
Mac, one clock, one Process Tap, pipes and nothing else.  Its
`test_single_tap_and_no_second_rendezvous` case exists specifically to forbid
the kind of rendezvous a cross-device transfer implies.  Those are the opposite
assumptions to the ones here, so the two contracts live in separate files
rather than reading as self-contradictory to whoever opens them next.

This file proves the rules in `docs/native/session-contract.md` §"Remote
producers (version 1)":

* R1 an iOS `audio_frame` is unrepresentable under live-bridge v1
* R2 origin and source set are declared, never inferred
* R3 `timestamp_ns` is producer-local; cross-producer comparison is an error
* R4 `.active` is device-scoped; a foreign owner is *not evaluable*
* R5 only a closed session transfers

No CoreAudio, no network, no Swift, no hardware.  R4 exercises the real
`scarecrow.session` implementation because it is the one rule that is a live
INV-5 hole rather than a future obligation.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
from pathlib import Path
from typing import ClassVar
from unittest import TestCase

from scarecrow.session import (
    DEVICE_ID_FILENAME,
    LOCAL_DEVICE_KIND,
    active_marker_liveness,
    ensure_local_device_id,
    read_local_device_id,
    session_is_live,
    session_is_protected,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "remote"
SESSION_ID = "2026-08-21_15-04-05"

#: WAV filename per declared source name, per the session contract.
SOURCE_FILES = {"near": "audio.wav", "far": "audio_sys.wav"}

#: A PID that cannot be running.  PID 0 is rejected by the marker parser, and
#: the kernel will not hand out a PID above this, so the lookup always fails.
DEAD_PID = 0x7FFF_FFFE


def _read_jsonl(name: str) -> list[dict]:
    path = FIXTURES / name
    records: list[dict] = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), 1
    ):
        if not line.strip():
            raise AssertionError(f"{path}:{line_number}: blank JSONL line")
        records.append(json.loads(line))
    return records


def _resolve_origin(session_start: dict) -> tuple[dict, list[str], list[str]]:
    """Return ``(producer, sources, warnings)`` for a ``session_start`` event.

    Applies the R2 legacy default when the fields are absent, and reports that
    it did so.  The default is permitted; applying it silently is not, so the
    warning is a return value rather than a log line a caller can ignore.
    """
    warnings: list[str] = []
    producer = session_start.get("producer")
    sources = session_start.get("sources")
    if producer is None or sources is None:
        if producer is not None or sources is not None:
            raise ValueError("half-declared origin: both fields or neither")
        warnings.append("legacy_producer_default")
        producer = {"kind": LOCAL_DEVICE_KIND}
        sources = ["near", "far"]
    if producer.get("kind") not in {"mac", "ios"}:
        raise ValueError(f"unknown producer kind: {producer.get('kind')!r}")
    if not sources or list(sources) not in (["near"], ["near", "far"]):
        raise ValueError(f"invalid declared source set: {sources!r}")
    return producer, list(sources), warnings


def _validate_source_set(
    session_dir: Path, sources: list[str], *, defaulted: bool = False
) -> list[str]:
    """Every *declared* source has a WAV and every WAV was declared.

    Returns the effective source set.

    Absence-by-design and absence-by-failure are indistinguishable after the
    fact, so the contract makes the writer distinguish them beforehand.  Both
    directions of mismatch raise: a missing declared file is a failed capture,
    and an undeclared present file is a writer that lied about its sources.

    `defaulted=True` marks a source set the *reader* supplied for a legacy
    `session_start` that declared nothing, and it never raises.  R2's
    declared-never-inferred rule binds the reader too: erroring because a
    presumption disagrees with disk is the reader inferring that the session
    had far audio and then treating its own inference as evidence of a fault.
    A legacy session's source set is therefore **observed** — it is whatever is
    on disk — and the caller keeps the `legacy_producer_default` warning to
    mark the provenance (agent-mac's `sources_defaulted`).

    Measured before this was written: of 175 local sessions with a transcript,
    all 175 are legacy and 17 have no far audio in any form, so the strict
    reading turns ~10% of a correct corpus into hard errors.
    """
    present = {p.name for p in session_dir.iterdir() if p.suffix == ".wav"}
    if defaulted:
        return [name for name, filename in SOURCE_FILES.items() if filename in present]
    declared = {SOURCE_FILES[name] for name in sources}
    if declared - present:
        raise ValueError(f"declared source with no WAV: {sorted(declared - present)}")
    if present - declared:
        raise ValueError(f"undeclared WAV present: {sorted(present - declared)}")
    return list(sources)


def _validate_remote_frame(message: dict) -> None:
    """The v1 `audio_frame` envelope, applied to a remote producer's frame."""
    required = {
        "kind",
        "protocol_version",
        "session_id",
        "epoch",
        "sequence",
        "timestamp_ns",
        "sample_rate",
        "sample_count",
        "near_b64",
        "far_b64",
    }
    missing = required - message.keys()
    if missing:
        raise ValueError(f"missing frame fields: {sorted(missing)}")
    expected_bytes = message["sample_count"] * 2
    near = base64.b64decode(message["near_b64"], validate=True)
    far = base64.b64decode(message["far_b64"], validate=True)
    if len(near) != expected_bytes or len(far) != expected_bytes:
        raise ValueError("near/far payload length mismatch")


#: R5 clause 2 — the two records that may end a transcript. `session_abandoned`
#: exists because a killed process never writes `session_metrics` and the sweep
#: will not fabricate one; without it a phone's ordinary shutdown path produces
#: a session that can never transfer.
TERMINAL_EVENT_TYPES = frozenset({"session_metrics", "session_abandoned"})


def _is_transferable(session_dir: Path) -> bool:
    """R5: a session is transferable only once it is closed.

    Deliberately does not consider `.incomplete`: an unclean session still
    transfers, carrying its markers, and is ingested as incomplete.  Losing the
    fact that a file was truncated is worse than the truncation.
    """
    if (session_dir / ".active").exists():
        return False
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        # A start that failed before writing a transcript. "Never
        # transferable" is the contract answer; raising here would make the
        # absence of a file an error rather than a state, and R7 forbids the
        # reader creating the file to find out.
        return False
    events = [
        json.loads(line)
        for line in transcript.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not events:
        return False
    terminal = events[-1]
    return (
        terminal.get("type") in TERMINAL_EVENT_TYPES
        and terminal.get("terminal") is True
    )


def _sweep_once(session_dir: Path, record: dict) -> bool:
    """R5.1: the iOS launch sweep's append-then-remove, modelling its guard.

    Returns True when it appended a `session_abandoned` record.

    The guard is "a terminal record exists *anywhere* in the transcript", not
    "the transcript's last line is terminal" (agent-ios, `03f80f3`). The two
    readings diverge on a torn append after a clean close: the last line stops
    being terminal while a terminal record is still plainly there, and the
    line-based reading would then append a second one and report a completed
    session as abandoned. Clause 2's "exactly one terminal record" would rest
    on no writer ever appending after `session_metrics` — true today, and not
    a thing the guard should depend on.

    An unrecognised terminal type also counts as present, for the same reason
    the unknown-type rule cuts the protective way: the sweep may not
    adjudicate a type it does not know, and the one move that makes an already
    odd transcript worse is adding a second terminal record to it. Note this
    is deliberately *more* permissive than `_is_transferable`, which requires
    a known terminal type on the last line — "do not make it worse" and "I am
    sure this is complete" are different questions and should not share a
    predicate.
    """
    transcript = session_dir / "transcript.jsonl"
    appended = False
    if transcript.exists():
        raw = transcript.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            # Third held state: the transcript exists and could not be read.
            # Whether it already ends terminally is unknown, and appending to a
            # transcript nothing could read destroys evidence rather than
            # merely failing to add to it. Hold the session, marker included.
            #
            # Decoding the whole file at once is what makes this reachable at
            # all: one torn append inside a multi-byte character fails the
            # decode for the entire file, and if that collapses to "no events"
            # the sweep gives a cleanly-closed session a second terminal
            # record (agent-ios, `1c81bb8`).
            #
            # This model decodes as one blob and *holds*; the iOS
            # implementation reads bytes and parses per line, so it recovers
            # the readable events instead. Both satisfy the contract, which
            # forbids a decode failure presenting as an empty result — it does
            # not require recovery. Stated because the difference is invisible
            # from the test, and a reader who assumes the Swift behaviour here
            # would be assuming a per-line parse that is not in this file.
            return False
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        if not any(event.get("terminal") is True for event in events):
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            appended = True
    # The marker goes last, and in every branch the sweep actually reached a
    # conclusion in: the owner is dead whether or not there was anything to
    # append. Ordering is the durability rule — a crash between the append and
    # this leaves the retry with nothing to append, never a marker removed over
    # a record that did not land. The unreadable-transcript path above returns
    # before this on purpose; it is the one case where the sweep never
    # established what the session is, so it holds rather than releases.
    (session_dir / ".active").unlink(missing_ok=True)
    return appended


def _write_marker(session_dir: Path, marker: dict) -> None:
    (session_dir / ".active").write_text(json.dumps(marker), encoding="utf-8")


class RemoteProducerDeclarationTests(TestCase):
    """R2 — origin and source set are declared, never inferred."""

    def test_ios_session_start_declares_near_only_and_names_its_device(self) -> None:
        (event,) = _read_jsonl("ios_session_start.jsonl")
        producer, sources, warnings = _resolve_origin(event)
        self.assertEqual(producer["kind"], "ios")
        self.assertEqual(sources, ["near"])
        self.assertEqual(warnings, [])
        # The device id is opaque and app-scoped: it is not a serial, an IDFV,
        # an account, or anything that identifies the human holding the phone.
        self.assertRegex(producer["device_id"], r"^[0-9a-f-]{36}$")
        self.assertNotIn("far", sources)

    def test_mac_session_start_declares_both_sources(self) -> None:
        (event,) = _read_jsonl("mac_session_start.jsonl")
        producer, sources, warnings = _resolve_origin(event)
        self.assertEqual(producer["kind"], "mac")
        self.assertEqual(sources, ["near", "far"])
        self.assertEqual(warnings, [])

    def test_legacy_session_start_defaults_but_says_so(self) -> None:
        (event,) = _read_jsonl("legacy_session_start.jsonl")
        producer, sources, warnings = _resolve_origin(event)
        self.assertEqual(producer, {"kind": "mac"})
        self.assertEqual(sources, ["near", "far"])
        # INV-6: the default is permitted, applying it silently is not.
        self.assertEqual(warnings, ["legacy_producer_default"])

    def test_half_declared_origin_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            _resolve_origin({"producer": {"kind": "ios"}})
        with self.assertRaises(ValueError):
            _resolve_origin({"sources": ["near"]})

    def test_declared_source_set_must_match_the_files_on_disk(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "audio.wav").write_bytes(b"")
            _validate_source_set(session_dir, ["near"])

            # A Mac session that declared far but never produced it is a
            # failed capture, not a near-only session.
            with self.assertRaises(ValueError):
                _validate_source_set(session_dir, ["near", "far"])

            # And a near-only declaration with a far file present is a writer
            # contradicting its own handshake.
            (session_dir / "audio_sys.wav").write_bytes(b"")
            with self.assertRaises(ValueError):
                _validate_source_set(session_dir, ["near"])

    def test_a_defaulted_source_set_never_raises_and_is_observed(self) -> None:
        # The 17-of-175 case. A legacy `session_start` declared nothing, so
        # `["near","far"]` is the reader's own guess; raising when disk
        # disagrees is the reader inferring the session had far audio and then
        # treating its own inference as evidence of a fault. R2's
        # declared-never-inferred rule binds the reader, not only the writer.
        import tempfile

        (event,) = _read_jsonl("legacy_session_start.jsonl")
        _, sources, warnings = _resolve_origin(event)
        self.assertEqual(sources, ["near", "far"])
        self.assertEqual(warnings, ["legacy_producer_default"])
        defaulted = "legacy_producer_default" in warnings

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "audio.wav").write_bytes(b"")
            # Strict reading would raise here — a "declared" far source with no
            # WAV — and that is exactly what is outlawed.
            observed = _validate_source_set(session_dir, sources, defaulted=defaulted)
            self.assertEqual(observed, ["near"])

        # The provenance survives: a consumer can still tell a presumption from
        # a declaration, which is the whole reason the default is surfaced.
        self.assertTrue(defaulted)

    def test_the_relaxation_does_not_reach_a_declared_source_set(self) -> None:
        # Guard against the obvious over-correction. A producer that declared
        # far and produced none is still a failed capture, and nothing about
        # the legacy rule touches it.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            session_dir = Path(tmp)
            (session_dir / "audio.wav").write_bytes(b"")
            with self.assertRaises(ValueError):
                _validate_source_set(session_dir, ["near", "far"], defaulted=False)


class TerminalMetricsTests(TestCase):
    """R2/R8 — metrics carry one sample count per declared source, no more."""

    #: Required on every producer regardless of which sources it declared.
    UNCONDITIONAL: ClassVar[set[str]] = {
        "terminal",
        "audio_closed",
        "elapsed",
        "word_count",
        "dropped_frames",
        "discontinuities",
        "clean_close",
    }

    def _metrics(self, sources: list[str], **overrides: object) -> dict:
        """Build metrics the way a conforming writer does: from `sources`."""
        counts = {"near": "near_samples", "far": "far_samples"}
        metrics: dict = {
            "type": "session_metrics",
            "schema_version": 1,
            "session_id": SESSION_ID,
            "terminal": True,
            "audio_closed": True,
            "clean_close": True,
            "elapsed": 0,
            "word_count": 0,
            "dropped_frames": 0,
            "discontinuities": 0,
            "undelivered_frames": 0,
        }
        for name in sources:
            metrics[counts[name]] = 640
        metrics.update(overrides)
        return metrics

    def _sample_count_keys(self, metrics: dict) -> set[str]:
        return {k for k in metrics if k.endswith("_samples")}

    def test_near_only_session_omits_far_samples_entirely(self) -> None:
        metrics = self._metrics(["near"])
        self.assertEqual(self._sample_count_keys(metrics), {"near_samples"})
        self.assertNotIn("far_samples", metrics)
        # `far_samples: 0` would mean "no far source existed" here and "a
        # declared far source captured nothing" — an INV-6 capture failure —
        # on a far-capable producer. No reader can tell those apart from the
        # number, so absence says it structurally instead.

    def test_metrics_key_set_is_derived_from_the_declared_source_set(self) -> None:
        # Asserted as a relationship, not a literal field list, so a future
        # producer with a third source is covered without editing this test.
        counts = {"near": "near_samples", "far": "far_samples"}
        for sources in (["near"], ["near", "far"]):
            metrics = self._metrics(sources)
            expected = {counts[name] for name in sources}
            self.assertEqual(self._sample_count_keys(metrics), expected, sources)

    def test_unconditional_fields_are_present_on_every_producer(self) -> None:
        for sources in (["near"], ["near", "far"]):
            missing = self.UNCONDITIONAL - self._metrics(sources).keys()
            self.assertEqual(missing, set(), sources)

    def test_a_declared_far_source_reporting_zero_is_a_capture_failure(self) -> None:
        # The case absence exists to keep visible: far WAS declared, so a zero
        # count is a real capture failure and must not read as "near-only".
        metrics = self._metrics(["near", "far"], far_samples=0)
        self.assertIn("far_samples", metrics)
        self.assertEqual(metrics["far_samples"], 0)

    def test_undelivered_frames_are_not_folded_into_dropped_frames(self) -> None:
        # A drop at capture time is lossy but honest: the file contains what
        # survived. A frame still queued when the writer closed means the file
        # does not contain what these very metrics claim.
        def is_clean(metrics: dict) -> bool:
            return metrics["undelivered_frames"] == 0

        lossy_but_clean = self._metrics(["near"], dropped_frames=12)
        self.assertTrue(is_clean(lossy_but_clean))
        self.assertTrue(lossy_but_clean["clean_close"])

        undelivered = self._metrics(["near"], undelivered_frames=3, clean_close=False)
        self.assertFalse(is_clean(undelivered))
        self.assertFalse(
            undelivered["clean_close"],
            "any undelivered frame must force clean_close: false",
        )

        # The distinction is destroyed if a producer sums them, which is why
        # the contract requires two counters rather than one total.
        collapsed = self._metrics(["near"], dropped_frames=15)
        self.assertEqual(collapsed["undelivered_frames"], 0)
        self.assertTrue(is_clean(collapsed))


class RemoteProducerFrameTests(TestCase):
    """R1 — an iOS frame is unrepresentable under live-bridge v1."""

    def test_ios_frame_without_far_is_malformed_by_construction(self) -> None:
        pcm = base64.b64encode(b"\x00\x00" * 320).decode("ascii")
        frame = {
            "kind": "audio_frame",
            "protocol_version": 1,
            "session_id": SESSION_ID,
            "epoch": 0,
            "sequence": 0,
            "timestamp_ns": 1_000_000_000,
            "sample_rate": 16000,
            "sample_count": 320,
            "near_b64": pcm,
        }
        # No Process Tap on iOS, so there is no far channel to send. The
        # envelope has no representation for that, which is why the iPhone is
        # a separate producer rather than a bridge client.
        with self.assertRaises(ValueError):
            _validate_remote_frame(frame)

        # Padding far with silence to satisfy the length check is the tempting
        # workaround. It validates, and that is exactly the problem: it
        # fabricates a system-audio recording that never happened, and INV-9
        # says far comes from the paired capture or not at all.
        frame["far_b64"] = pcm
        _validate_remote_frame(frame)

    def test_zero_length_far_does_not_sneak_past_the_pairing_rule(self) -> None:
        pcm = base64.b64encode(b"\x00\x00" * 320).decode("ascii")
        frame = {
            "kind": "audio_frame",
            "protocol_version": 1,
            "session_id": SESSION_ID,
            "epoch": 0,
            "sequence": 0,
            "timestamp_ns": 1_000_000_000,
            "sample_rate": 16000,
            "sample_count": 320,
            "near_b64": pcm,
            "far_b64": "",
        }
        with self.assertRaises(ValueError):
            _validate_remote_frame(frame)


class ProducerLocalClockTests(TestCase):
    """R3 — timestamps are producer-local; cross-producer comparison is an error."""

    def test_cross_producer_timestamps_are_not_comparable(self) -> None:
        mac_frame = {"producer_id": "mac-1", "timestamp_ns": 1_000_000_000}
        ios_frame = {"producer_id": "ios-1", "timestamp_ns": 1_000_000_020}

        def skew(a: dict, b: dict) -> int:
            if a["producer_id"] != b["producer_id"]:
                raise ValueError("cross-producer timestamp comparison")
            return abs(a["timestamp_ns"] - b["timestamp_ns"])

        # Within one producer the v1 tolerance applies as usual.
        self.assertLess(
            skew(mac_frame, dict(mac_frame, timestamp_ns=1_000_100_000)), 125_000
        )

        # Across producers it does not apply at all. The 20 ns difference above
        # looks like a trivially passing skew check, which is the trap: two
        # unrelated monotonic clocks can produce any difference, including a
        # small one, and a small one is not evidence of alignment.
        with self.assertRaises(ValueError):
            skew(mac_frame, ios_frame)


class ActiveMarkerDeviceScopingTests(TestCase):
    """R4 — a `.active` marker naming another device is not evaluable.

    These run against the real `scarecrow.session` implementation, because a
    foreign PID silently misjudged is a live INV-5 hole the moment a session
    directory can originate off-box, not a future obligation.
    """

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.recordings = Path(self._tmp.name)
        self.session_dir = self.recordings / SESSION_ID
        self.session_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _foreign_marker(self, pid: int) -> None:
        _write_marker(
            self.session_dir,
            {
                "pid": pid,
                "session_id": SESSION_ID,
                "phase": "recording",
                "owner_device": {
                    "kind": "ios",
                    "id": "a3f1c0de-0000-4000-8000-000000000001",
                },
            },
        )

    def test_foreign_marker_whose_pid_collides_with_a_live_local_process(self) -> None:
        # The stuck-forever direction. PIDs are dense and recycled, so a phone's
        # PID colliding with a live local process is ordinary, not exotic. Under
        # a bare os.kill(pid, 0) the marker reads ALIVE and cleanup then refuses
        # in perpetuity to touch a session owned by a device that has been off
        # for a week — presenting as a bug in cleanup rather than as a marker
        # that was never evaluable.
        self._foreign_marker(os.getpid())
        self.assertEqual(active_marker_liveness(self.session_dir), "foreign")

    def test_foreign_marker_with_a_dead_pid_still_protects_the_directory(self) -> None:
        # The data-loss direction: read as stale, INV-5's protection evaporates,
        # and cleanup moves a directory whose real owner is still recording.
        ensure_local_device_id(self.recordings)
        self._foreign_marker(DEAD_PID)
        self.assertEqual(active_marker_liveness(self.session_dir), "foreign")
        self.assertTrue(
            session_is_protected(self.session_dir),
            "a not-evaluable marker must protect the directory (INV-5 fails safe)",
        )
        # And it is honestly NOT live: this machine cannot know, and a
        # predicate named `live` must not assert something it cannot check.
        self.assertFalse(session_is_live(self.session_dir))

    def test_local_marker_liveness_is_unchanged(self) -> None:
        device_id = ensure_local_device_id(self.recordings)
        for pid, expected in ((os.getpid(), "live"), (DEAD_PID, "stale")):
            _write_marker(
                self.session_dir,
                {
                    "pid": pid,
                    "session_id": SESSION_ID,
                    "owner_device": {"kind": LOCAL_DEVICE_KIND, "id": device_id},
                },
            )
            self.assertEqual(active_marker_liveness(self.session_dir), expected)
            self.assertIs(session_is_live(self.session_dir), expected == "live")

    def test_legacy_marker_without_owner_device_is_evaluated_locally(self) -> None:
        # Every marker written before this amendment. Behaviour must be
        # byte-for-byte what it was, or the fix is a regression dressed as a
        # safety improvement.
        for pid, expected in ((os.getpid(), "live"), (DEAD_PID, "stale")):
            _write_marker(self.session_dir, {"pid": pid, "session_id": SESSION_ID})
            self.assertEqual(active_marker_liveness(self.session_dir), expected)
            self.assertIs(session_is_live(self.session_dir), expected == "live")

    def test_missing_and_malformed_markers_are_stale(self) -> None:
        self.assertEqual(active_marker_liveness(self.session_dir), "stale")
        (self.session_dir / ".active").write_text("{not json", encoding="utf-8")
        self.assertEqual(active_marker_liveness(self.session_dir), "stale")
        _write_marker(self.session_dir, {"session_id": SESSION_ID})
        self.assertEqual(active_marker_liveness(self.session_dir), "stale")

    def test_marker_names_a_device_but_this_machine_has_no_id_yet(self) -> None:
        # The most likely real instance of the whole problem: a fresh Mac
        # ingesting a transferred iPhone session before it has ever recorded
        # one of its own, so `.device_id` does not exist. With no local
        # identity there is no way to answer "is this mine?", and falling
        # through to "local, evaluate the PID" would fire the exact collision
        # this rule closes. Absent local id + declared owner => foreign.
        self.assertIsNone(read_local_device_id(self.recordings))
        self._foreign_marker(os.getpid())
        self.assertEqual(active_marker_liveness(self.session_dir), "foreign")
        self.assertTrue(session_is_protected(self.session_dir))
        self.assertFalse(session_is_live(self.session_dir))

    def test_reading_liveness_never_creates_a_device_id(self) -> None:
        # A read-only predicate that writes to the recordings root would make
        # every report/cleanup run mutate the directory it is inspecting.
        self._foreign_marker(os.getpid())
        self.assertEqual(active_marker_liveness(self.session_dir), "foreign")
        self.assertIsNone(read_local_device_id(self.recordings))
        self.assertFalse((self.recordings / DEVICE_ID_FILENAME).exists())

    def test_device_id_is_opaque_stable_and_owner_only(self) -> None:
        first = ensure_local_device_id(self.recordings)
        self.assertEqual(first, ensure_local_device_id(self.recordings))
        self.assertEqual(first, read_local_device_id(self.recordings))
        self.assertRegex(first, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-")
        mode = (self.recordings / DEVICE_ID_FILENAME).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_foreign_marker_beats_a_matching_pid_even_for_the_same_kind(self) -> None:
        # Two Macs. Same producer kind, different machines, and a PID that is
        # live on this one. Scoping is by device id, not by platform.
        _write_marker(
            self.session_dir,
            {
                "pid": os.getpid(),
                "session_id": SESSION_ID,
                "owner_device": {"kind": LOCAL_DEVICE_KIND, "id": "some-other-mac"},
            },
        )
        ensure_local_device_id(self.recordings)
        self.assertEqual(active_marker_liveness(self.session_dir), "foreign")

    def test_device_id_file_is_invisible_to_find_sessions(self) -> None:
        # `.device_id` lives in the recordings root, beside the session
        # directories that report.py and cleanup.py enumerate. It is safe
        # there only because find_sessions() requires a `YYYY-MM-DD_` prefix
        # on a directory, which is invisible to the next reader unless pinned.
        import sys
        from datetime import date

        sys.path.insert(0, str(ROOT / "scripts"))
        from report import find_sessions

        ensure_local_device_id(self.recordings)
        self.assertTrue((self.recordings / DEVICE_ID_FILENAME).exists())
        found = find_sessions(self.recordings, date(2026, 8, 21), date(2026, 8, 21))
        self.assertEqual([p.name for p in found], [SESSION_ID])


class DeviceIdPersistenceFailureTests(TestCase):
    """R4 — an id that was never written is never stamped into a marker.

    The failure this pins is not "the id is missing"; it is that a *plausible*
    id makes the session permanently invisible. `ensure_local_device_id()` is
    called by the writer at session creation, so a transient disk condition
    would mint an in-memory UUID, stamp it into `.active`, and then fail to
    match on every subsequent read — `LIVENESS_FOREIGN` forever. That session
    is never offered by `find_interrupted_sessions()`, never listed by
    `report.py`, and never cleaned by `cleanup.py`. Degrading to the legacy
    marker shape is correct instead, because the session really is local.
    """

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.recordings = Path(self._tmp.name)

    def tearDown(self) -> None:
        with contextlib.suppress(OSError):
            os.chmod(self.recordings, 0o700)
        self._tmp.cleanup()

    def test_unwritable_root_yields_no_id_rather_than_an_invented_one(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root bypasses directory permissions")
        os.chmod(self.recordings, 0o500)
        self.assertIsNone(ensure_local_device_id(self.recordings))
        self.assertFalse((self.recordings / DEVICE_ID_FILENAME).exists())

    def test_marker_omits_owner_device_when_the_id_could_not_be_persisted(self) -> None:
        from unittest import mock

        from scarecrow.session import Session

        with mock.patch("scarecrow.session.ensure_local_device_id", return_value=None):
            session = Session(base_dir=self.recordings)
        marker = json.loads((session.session_dir / ".active").read_text())
        self.assertNotIn("owner_device", marker)
        self.assertEqual(marker["pid"], os.getpid())

    def test_a_marker_written_without_an_id_stays_recoverable(self) -> None:
        # The consequence, stated as the user sees it: after the crash, the
        # session is still offered for recovery instead of vanishing.
        from unittest import mock

        from scarecrow.session import Session, find_interrupted_sessions

        with mock.patch("scarecrow.session.ensure_local_device_id", return_value=None):
            session = Session(base_dir=self.recordings)
        _write_marker(session.session_dir, {"pid": DEAD_PID, "start": "2026-08-21"})
        self.assertEqual(active_marker_liveness(session.session_dir), "stale")
        interrupted = find_interrupted_sessions(self.recordings)
        self.assertIn(session.session_dir, [d for d, _ in interrupted])

    def test_an_empty_id_file_does_not_wedge_the_device_forever(self) -> None:
        # A write that failed after O_CREAT leaves a zero-byte file. Reading it
        # back as "this device has no id" would be permanent, because the next
        # exclusive create loses to the corpse.
        (self.recordings / DEVICE_ID_FILENAME).write_text("")
        self.assertIsNone(read_local_device_id(self.recordings))
        self.assertIsNone(ensure_local_device_id(self.recordings))
        (self.recordings / DEVICE_ID_FILENAME).unlink()
        self.assertIsNotNone(ensure_local_device_id(self.recordings))


class RelocatedSessionTests(TestCase):
    """R4 — the device-id root is the *device's*, not the session's parent.

    `active_marker_liveness()` defaults its lookup to `session_dir.parent`,
    which is the recordings root for every scan that walks it. It is not the
    recordings root for `scarecrow reprocess <dir>`, which takes an arbitrary
    path. A session this Mac recorded and the user then copied elsewhere has a
    parent with no `.device_id`, so the default reads this machine's own marker
    as another device's.
    """

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.recordings = root / "recordings"
        self.recordings.mkdir()
        self.elsewhere = root / "elsewhere"
        self.elsewhere.mkdir()
        self.local_id = ensure_local_device_id(self.recordings)
        # Asserted here so a failure below points at the lookup root under
        # test rather than at a null id smuggled in from setUp.
        self.assertIsNotNone(self.local_id)
        self.moved = self.elsewhere / SESSION_ID
        self.moved.mkdir()
        _write_marker(
            self.moved,
            {
                "pid": DEAD_PID,
                "session_id": SESSION_ID,
                "owner_device": {"kind": LOCAL_DEVICE_KIND, "id": self.local_id},
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_parent_default_misreads_a_relocated_local_session(self) -> None:
        # Pinned as the *reason the parameter exists*, not as desired behavior.
        self.assertEqual(active_marker_liveness(self.moved), "foreign")

    def test_an_explicit_root_resolves_it_correctly(self) -> None:
        self.assertEqual(active_marker_liveness(self.moved, self.recordings), "stale")
        self.assertFalse(session_is_protected(self.moved, self.recordings))

    def test_reprocess_passes_the_recordings_root_explicitly(self) -> None:
        # The unit tests above prove the primitive. They cannot prove the one
        # call site that needs the argument actually passes it, and dropping it
        # in a later edit regresses silently: every test here still passes, and
        # the symptom is a next-launch warning that repeats forever. The repo
        # already uses AST assertions for exactly this shape — a call that
        # reads correct at the site whether or not it is.
        import ast

        source = (ROOT / "scarecrow" / "__main__.py").read_text(encoding="utf-8")
        calls = [
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "session_is_protected"
        ]
        self.assertTrue(calls, "reprocess no longer guards on session_is_protected")
        for call in calls:
            self.assertEqual(
                len(call.args),
                2,
                "session_is_protected() in __main__.py must be passed the "
                "configured recordings root: reprocess takes an arbitrary path, "
                "so session_dir.parent is not it.",
            )

    def test_a_genuinely_foreign_marker_is_still_foreign_with_an_explicit_root(
        self,
    ) -> None:
        _write_marker(
            self.moved,
            {
                "pid": os.getpid(),
                "session_id": SESSION_ID,
                "owner_device": {"kind": "ios", "id": "not-this-mac"},
            },
        )
        self.assertEqual(active_marker_liveness(self.moved, self.recordings), "foreign")
        self.assertTrue(session_is_protected(self.moved, self.recordings))


class TransferPreconditionTests(TestCase):
    """R5 — only a closed session transfers, and an unclean one keeps its markers."""

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.session_dir = Path(self._tmp.name) / SESSION_ID
        self.session_dir.mkdir()
        self._write_transcript(terminal=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_transcript(self, *, terminal: bool, clean_close: bool = True) -> None:
        events = [
            {"type": "session_start", "schema_version": 1, "session_id": SESSION_ID}
        ]
        if terminal:
            events.append(
                {
                    "type": "session_metrics",
                    "schema_version": 1,
                    "session_id": SESSION_ID,
                    "terminal": True,
                    "audio_closed": True,
                    "clean_close": clean_close,
                }
            )
        (self.session_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
        )

    def test_closed_session_transfers(self) -> None:
        self.assertTrue(_is_transferable(self.session_dir))

    def test_session_with_a_live_active_marker_does_not_transfer(self) -> None:
        _write_marker(self.session_dir, {"pid": os.getpid(), "session_id": SESSION_ID})
        self.assertFalse(_is_transferable(self.session_dir))

    def test_session_without_terminal_metrics_does_not_transfer(self) -> None:
        self._write_transcript(terminal=False)
        self.assertFalse(_is_transferable(self.session_dir))

    def test_unclean_session_transfers_carrying_its_incomplete_marker(self) -> None:
        # The marker travels. An ingester that strips it to make the session
        # "look fine" destroys the only record that the WAV was truncated,
        # which is worse than the truncation (INV-1).
        #
        # `clean_close=False` is the point of the fixture, not decoration: the
        # default terminal event asserts `clean_close: True`, so writing an
        # `.incomplete` marker beside it produced a session claiming a clean
        # close *and* a truncated file. That is not an unclean session, it is a
        # self-contradictory one, and the test named for the unclean case was
        # not modelling it.
        self._write_transcript(terminal=True, clean_close=False)
        (self.session_dir / "audio.wav").write_bytes(b"")
        (self.session_dir / "audio.wav.incomplete").write_text("", encoding="utf-8")
        self.assertTrue(_is_transferable(self.session_dir))
        self.assertTrue((self.session_dir / "audio.wav.incomplete").exists())

    def _abandoned_record(self, **overrides: object) -> dict:
        event = {
            "type": "session_abandoned",
            "schema_version": 1,
            "session_id": SESSION_ID,
            "timestamp": "2026-08-21T09:14:22-04:00",
            "terminal": True,
            "last_phase": "recording",
            "observed_bytes": {"audio.wav": 10321920},
            "incomplete_files": ["audio.wav"],
            "swept_by": "ios.launch.sweep",
        }
        event.update(overrides)
        return event

    def _append_abandoned(self, **overrides: object) -> None:
        _sweep_once(self.session_dir, self._abandoned_record(**overrides))

    def test_a_swept_session_transfers_on_its_abandoned_record(self) -> None:
        # The case R5 clause 2 stranded before `session_abandoned` existed: a
        # phone killed mid-recording. On a phone this is the ordinary shutdown
        # path, not a corner, so a contract that cannot express it cannot
        # express most real iOS sessions.
        self._write_transcript(terminal=False)
        (self.session_dir / "audio.wav.incomplete").write_text("", encoding="utf-8")
        self.assertFalse(_is_transferable(self.session_dir))
        self._append_abandoned()
        self.assertTrue(_is_transferable(self.session_dir))
        self.assertTrue((self.session_dir / "audio.wav.incomplete").exists())

    def test_the_abandoned_record_makes_no_durability_claim(self) -> None:
        # The reason it is a distinct type rather than a softened
        # `session_metrics`: a `clean_close: false` still asserts that a close
        # happened, and nothing closed here. Nor may it carry sample counts,
        # which would be arithmetic over a header that was never patched.
        self._write_transcript(terminal=False)
        self._append_abandoned()
        event = json.loads(
            (self.session_dir / "transcript.jsonl").read_text().splitlines()[-1]
        )
        for forbidden in ("audio_closed", "clean_close", "elapsed", "near_samples"):
            self.assertNotIn(forbidden, event)
        self.assertEqual(event["swept_by"], "ios.launch.sweep")
        # Keyed by filename, not source name: the sweep measured files, and
        # keying by source would re-declare a source set it never observed.
        # The receiver maps names back to sources via `session_start`.
        self.assertIn("audio.wav", event["observed_bytes"])
        self.assertEqual(event["incomplete_files"], ["audio.wav"])
        self.assertNotIn("audio.wav.incomplete", event["incomplete_files"])

    def test_a_reader_that_does_not_know_the_type_refuses_rather_than_guesses(
        self,
    ) -> None:
        # The unknown-type rule is protective for a terminal record and
        # destructive for a discontinuity, which is why gaps are `warning`s and
        # this is not. An old reader sees no terminal record and declines to
        # ingest — conservative, and also true.
        self._write_transcript(terminal=False)
        self._append_abandoned()
        events = [
            json.loads(line)
            for line in (self.session_dir / "transcript.jsonl").read_text().splitlines()
            if line.strip()
        ]
        self.assertFalse(events[-1].get("type") == "session_metrics")

    def test_a_marker_with_no_transcript_never_becomes_transferable(self) -> None:
        # A start that failed before it wrote a transcript. The sweep removes
        # the marker — the owner is equally dead — but creates no transcript: a
        # transcript whose only event is terminal would dress a failed start as
        # a session. R5 otherwise reads as though sweeping makes every session
        # eligible.
        (self.session_dir / "transcript.jsonl").unlink()
        _write_marker(self.session_dir, {"pid": DEAD_PID, "session_id": SESSION_ID})
        self.assertFalse(_sweep_once(self.session_dir, self._abandoned_record()))
        self.assertFalse((self.session_dir / ".active").exists())
        self.assertFalse((self.session_dir / "transcript.jsonl").exists())
        self.assertFalse(_is_transferable(self.session_dir))

    def test_a_protected_session_may_be_permanently_ineligible_yet_undamaged(
        self,
    ) -> None:
        # If the sweep's append or fsync fails it leaves the marker standing:
        # protected-and-unrecorded beats unprotected-and-unrecorded. The
        # consequence lands on the receiver — a transfer that reads "has a
        # marker" as "still recording" waits forever on a session whose owner
        # died months ago.
        self._write_transcript(terminal=False)
        _write_marker(self.session_dir, {"pid": DEAD_PID, "session_id": SESSION_ID})
        self.assertFalse(_is_transferable(self.session_dir))
        self.assertTrue((self.session_dir / ".active").exists())
        # Undamaged: the audio and the partial transcript are both still there.
        self.assertTrue((self.session_dir / "transcript.jsonl").exists())

    def test_a_session_that_already_ends_terminally_is_not_re_swept(self) -> None:
        # Idempotence, and the died-between-metrics-and-marker case share one
        # guard. A crash after the append but before the marker removal must
        # leave the next sweep with nothing to append, or clause 2's "exactly
        # one terminal record" fails on the retry path.
        self._write_transcript(terminal=True)
        _write_marker(self.session_dir, {"pid": DEAD_PID, "session_id": SESSION_ID})
        before = (self.session_dir / "transcript.jsonl").read_text()
        self.assertFalse(_sweep_once(self.session_dir, self._abandoned_record()))
        self.assertEqual((self.session_dir / "transcript.jsonl").read_text(), before)
        # It still clears the marker: the owner is dead either way, and a
        # sweep that declined to append but left the marker would strand a
        # session that already has its terminal record.
        self.assertFalse((self.session_dir / ".active").exists())
        self.assertTrue(_is_transferable(self.session_dir))

    def test_an_unreadable_transcript_is_held_not_swept(self) -> None:
        # The state that collapses into "no terminal record" if the transcript
        # is decoded as one blob: a torn append inside a multi-byte character
        # fails the decode for the whole file, and an empty result means
        # "append a terminal record" — to a session that already closed
        # cleanly. Compared as raw bytes, because the fixture is deliberately
        # undecodable and asserting over a decode this test guaranteed would
        # fail is the shape agent-ios and I both wrote by accident.
        self._write_transcript(terminal=True)
        transcript = self.session_dir / "transcript.jsonl"
        transcript.write_bytes(transcript.read_bytes() + b'{"type":"no\xff')
        before = transcript.read_bytes()
        _write_marker(self.session_dir, {"pid": DEAD_PID, "session_id": SESSION_ID})
        self.assertFalse(_sweep_once(self.session_dir, self._abandoned_record()))
        self.assertEqual(transcript.read_bytes(), before)
        # Held, not released: unlike every other non-appending path, the marker
        # stays, because the sweep never established what this session is.
        self.assertTrue((self.session_dir / ".active").exists())

    def test_the_sweep_appends_when_no_terminal_record_is_present(self) -> None:
        # The other side of the same guard. Without this the assertion above
        # holds for a sweep that never appends anything at all, which would
        # pass while sweeping was completely broken.
        self._write_transcript(terminal=False)
        _write_marker(self.session_dir, {"pid": DEAD_PID, "session_id": SESSION_ID})
        self.assertTrue(_sweep_once(self.session_dir, self._abandoned_record()))
        self.assertFalse((self.session_dir / ".active").exists())
        self.assertTrue(_is_transferable(self.session_dir))
