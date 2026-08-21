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


def _validate_source_set(session_dir: Path, sources: list[str]) -> None:
    """Every declared source has a WAV and every WAV was declared.

    Absence-by-design and absence-by-failure are indistinguishable after the
    fact, so the contract makes the writer distinguish them beforehand.  Both
    directions of mismatch raise: a missing declared file is a failed capture,
    and an undeclared present file is a writer that lied about its sources.
    """
    declared = {SOURCE_FILES[name] for name in sources}
    present = {p.name for p in session_dir.iterdir() if p.suffix == ".wav"}
    if declared - present:
        raise ValueError(f"declared source with no WAV: {sorted(declared - present)}")
    if present - declared:
        raise ValueError(f"undeclared WAV present: {sorted(present - declared)}")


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


def _is_transferable(session_dir: Path) -> bool:
    """R5: a session is transferable only once it is closed.

    Deliberately does not consider `.incomplete`: an unclean session still
    transfers, carrying its markers, and is ingested as incomplete.  Losing the
    fact that a file was truncated is worse than the truncation.
    """
    if (session_dir / ".active").exists():
        return False
    events = [
        json.loads(line)
        for line in (session_dir / "transcript.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    if not events:
        return False
    terminal = events[-1]
    return (
        terminal.get("type") == "session_metrics" and terminal.get("terminal") is True
    )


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


class TerminalMetricsTests(TestCase):
    """R2/R8 — the terminal event keeps one shape across producers."""

    REQUIRED: ClassVar[set[str]] = {
        "terminal",
        "audio_closed",
        "elapsed",
        "word_count",
        "near_samples",
        "far_samples",
        "dropped_frames",
        "discontinuities",
        "clean_close",
    }

    def _ios_metrics(self, **overrides: object) -> dict:
        metrics = {
            "type": "session_metrics",
            "schema_version": 1,
            "session_id": SESSION_ID,
            "terminal": True,
            "audio_closed": True,
            "clean_close": True,
            "elapsed": 0,
            "word_count": 0,
            "near_samples": 640,
            "far_samples": 0,
            "dropped_frames": 0,
            "discontinuities": 0,
            "undelivered_frames": 0,
        }
        metrics.update(overrides)
        return metrics

    def test_near_only_producer_still_reports_every_required_field(self) -> None:
        # One terminal-event shape for every producer. Making `far_samples`
        # optional would fork the schema by origin and force every reader to
        # handle two shapes, to remove an ambiguity that the declared source
        # set has already removed.
        missing = self.REQUIRED - self._ios_metrics().keys()
        self.assertEqual(missing, set())

    def test_far_samples_zero_is_only_readable_against_the_source_set(self) -> None:
        def far_capture_failed(metrics: dict, sources: list[str]) -> bool:
            """True only if a *declared* far source captured nothing."""
            if "far" not in sources:
                return False  # no far source existed; zero is not a failure
            return metrics["far_samples"] == 0

        metrics = self._ios_metrics()
        # Near-only: zero means "there was no far source".
        self.assertFalse(far_capture_failed(metrics, ["near"]))
        # Same zero, declared far: now it is a capture failure INV-6 must
        # surface. The number alone cannot distinguish these.
        self.assertTrue(far_capture_failed(metrics, ["near", "far"]))

    def test_undelivered_frames_are_not_folded_into_dropped_frames(self) -> None:
        # A drop at capture time is lossy but honest: the file contains what
        # survived. A frame still queued when the writer closed means the file
        # does not contain what these very metrics claim.
        def is_clean(metrics: dict) -> bool:
            return metrics["undelivered_frames"] == 0

        lossy_but_clean = self._ios_metrics(dropped_frames=12)
        self.assertTrue(is_clean(lossy_but_clean))
        self.assertTrue(lossy_but_clean["clean_close"])

        undelivered = self._ios_metrics(undelivered_frames=3, clean_close=False)
        self.assertFalse(is_clean(undelivered))
        self.assertFalse(
            undelivered["clean_close"],
            "any undelivered frame must force clean_close: false",
        )

        # The distinction is destroyed if a producer sums them, which is why
        # the contract requires two counters rather than one total.
        collapsed = self._ios_metrics(dropped_frames=15)
        self.assertEqual(collapsed["undelivered_frames"], 0)
        self.assertTrue(is_clean(collapsed))


class DiagnosticsVocabularyTests(TestCase):
    """R8 — gaps are `warning` events; `null` and `0` are different claims."""

    def test_gap_is_a_warning_not_an_invented_event_type(self) -> None:
        # v1's event list is closed and readers retain-but-do-not-interpret
        # unknown types, so an invented `discontinuity` type would be silently
        # ignored — the wrong outcome for a gap in a recording (INV-6).
        gap = {
            "type": "warning",
            "schema_version": 1,
            "code": "audio_discontinuity",
            "epoch": 1,
            "previous_epoch": 0,
            "reason": "interruption_began",
            "estimated_lost_samples": 4800,
        }
        known_v1_types = {
            "session_start",
            "session_metrics",
            "session_end",
            "segment_boundary",
            "warning",
            "error",
            "note",
        }
        self.assertIn(gap["type"], known_v1_types)
        self.assertIn(
            gap["reason"],
            {
                "interruption_began",
                "interruption_ended",
                "media_services_reset",
                "route_change",
                "pause",
                "resume",
                "hardware_gap",
            },
        )

    def test_unmeasurable_loss_is_null_not_zero(self) -> None:
        # A user-requested pause loses an unknowable amount of audio. `null`
        # says "not measurable"; `0` would claim a measurement was taken and
        # came back empty, which is a different and false statement.
        paused = {
            "type": "warning",
            "code": "audio_discontinuity",
            "reason": "pause",
            "estimated_lost_samples": None,
        }
        self.assertIsNone(paused["estimated_lost_samples"])
        self.assertNotEqual(paused["estimated_lost_samples"], 0)


class OwnerFieldTests(TestCase):
    """R2 — `owner` is diagnostic; origin decisions key off `producer.kind`."""

    def test_owner_differs_by_component_and_is_not_the_origin_field(self) -> None:
        (ios,) = _read_jsonl("ios_session_start.jsonl")
        (mac,) = _read_jsonl("mac_session_start.jsonl")
        ios = dict(ios, owner="ios.session.writer")
        self.assertNotEqual(ios["owner"], mac["owner"])

        # A reader branching on `owner` is keying off "which code wrote this",
        # which is free to change without the origin changing at all.
        def origin_of(event: dict) -> str:
            producer, _sources, _warnings = _resolve_origin(event)
            return producer["kind"]

        self.assertEqual(origin_of(ios), "ios")
        self.assertEqual(origin_of(mac), "mac")
        # Same origin, different owner string: the branch must not move.
        self.assertEqual(origin_of(dict(ios, owner="native.session.writer")), "ios")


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

    def _write_transcript(self, *, terminal: bool) -> None:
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
                    "clean_close": True,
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
        (self.session_dir / "audio.wav").write_bytes(b"")
        (self.session_dir / "audio.wav.incomplete").write_text("", encoding="utf-8")
        self.assertTrue(_is_transferable(self.session_dir))
        self.assertTrue((self.session_dir / "audio.wav.incomplete").exists())
