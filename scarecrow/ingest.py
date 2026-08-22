"""Receiver-side inspection of a transferred session directory.

This is the Mac half of ``docs/native/session-contract.md``: it answers "may
this directory be ingested, and what does it actually contain?" for a session
directory produced by some *other* device.

Three properties shape everything here.

**It never writes.**  R7 makes a transferred directory immutable evidence.
Nothing in this module opens a file for writing, removes a ``.incomplete``
marker, re-stamps ``session_start``, or synthesises a declared source that is
missing.  A derived record belongs in a sidecar the receiver owns, outside the
transferred directory; :func:`inspect_session` returns one in memory and leaves
persistence to its caller.

**It reads a terminal record for its existence, never for its claims.**  R5.1's
``session_abandoned`` is written by a launch sweep that found a directory whose
owner had already died.  It asserts nothing — no ``clean_close``, no
``audio_closed``, no sample count, no ``elapsed`` — because the sweep is not
entitled to claim any of them, and its ``timestamp`` is *discovery* time rather
than end-of-recording.  So the scan below extracts exactly one thing from a
terminal record, its ``type``, and every quantity comes from re-measuring the
files.  ``session_abandoned`` does carry ``observed_bytes``, and this module
deliberately ignores it: that map is the sweep's observation at discovery time,
which can differ from the bytes on disk now, and code that measures only when
the record is missing has two behaviours to keep consistent where code that
always measures has one.

**A session can be permanently ineligible without being damaged.**  A sweep
whose ``fsync`` failed leaves the ``.active`` marker standing on purpose,
preferring protected-and-unrecorded to unprotected-and-unrecorded.  Eligibility
here therefore turns on the marker's *presence*, never on its liveness — see
:func:`_marker_finding`.
"""

from __future__ import annotations

import json
import logging
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow.session import (
    LIVENESS_FOREIGN,
    active_marker_liveness,
    segment_wav_is_incomplete,
)

log = logging.getLogger(__name__)

#: Severity levels for a :class:`Finding`. ``ERROR`` blocks ingestion;
#: ``WARNING`` is surfaced and ingestion proceeds. Named to match R8's
#: ``warning``/``error`` split, but the *codes* below are the receiver's own
#: namespace — R8's ``wav_*``/``jsonl_*`` codes belong to the producer and are
#: never minted here.
SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"

#: R2's declared source set, mapped to the filenames it names. This is a
#: separate mapping from ``session.resolve_audio_path()`` on purpose, and the
#: difference is not an oversight: that function answers "what is the canonical
#: playable audio for this local session's channel and segment", so it prefers a
#: post-compression ``.flac`` and speaks the local channel vocabulary
#: (``mic``/``sys``). Ingestion asks a narrower question — "is the file the
#: contract names present" — about a directory that has not been through this
#: Mac's compression stage, and R5 requires the WAVs to be closed before
#: transfer. Answering it through the flac-preferring resolver would report a
#: session as complete on the strength of a file the contract never described.
SOURCE_FILENAMES = {"near": "audio.wav", "far": "audio_sys.wav"}

#: Suffix of the zero-length marker a receiver leaves where a file the *sender*
#: could not read would have gone (``icloud-transfer.md`` §T10). The reason
#: rides in the filename -- ``transcript.jsonl.unreadable.io`` -- because the
#: manifest that carried it is a transport artifact and does not survive
#: ingest, so the marker is the only carrier there is.
UNREADABLE_MARKER_SUFFIX = ".unreadable"

#: §T10's constraint on the reason, which is sender-supplied data landing in a
#: path and so is bounded rather than trusted.
_VALID_REASON = re.compile(r"^[a-z0-9_]{1,32}$")

#: The two terminal record types of R5 clause 2. A reader that does not know
#: ``session_abandoned`` sees a session with no terminal record and refuses it,
#: which is both the conservative answer and the true one.
TERMINAL_TYPES = ("session_metrics", "session_abandoned")

#: R2's legacy default, applied as a unit and never silently.
LEGACY_PRODUCER = {"kind": "mac"}
LEGACY_SOURCES = ("near", "far")


@dataclass(frozen=True)
class Finding:
    """One surfaced observation about a session directory.

    ``code`` is stable and machine-readable; ``detail`` is for a human and is
    never parsed. Neither ever carries transcript text.
    """

    severity: str
    code: str
    detail: str


@dataclass(frozen=True)
class IngestReport:
    """What inspection found. Every quantity is measured, never quoted.

    There is deliberately no "session ended at" field. For a
    ``session_metrics`` session one could be derived; for a
    ``session_abandoned`` one it cannot, because the sweep only knows when it
    *found* the directory. Offering the field would mean either a value that
    silently means two different things or a ``None`` every caller has to
    remember to check, and the contract calls that difference "invisible in the
    shape". Callers that need a wall clock use :attr:`started_at`, whose R3
    error bound against another producer's clock is unbounded.
    """

    session_dir: Path
    session_id: str | None = None
    started_at: str | None = None
    producer_kind: str | None = None
    device_id: str | None = None
    #: The source set in force: declared by ``session_start``, or R2's legacy
    #: default. :attr:`sources_defaulted` says which.
    sources: tuple[str, ...] = ()
    sources_defaulted: bool = False
    terminal_kind: str | None = None
    #: Filename → byte length, re-measured from disk at inspection time, for
    #: every source in :attr:`sources` and every contract-named audio file
    #: present. A source whose file is absent is absent from this map too.
    measured_bytes: dict[str, int] = field(default_factory=dict)
    #: Filenames carrying a ``.incomplete`` marker. Keyed by the WAV's own name
    #: (``audio.wav``), matching R5.1's convention rather than the marker's
    #: name on disk (``audio.wav.incomplete``).
    incomplete_files: tuple[str, ...] = ()
    #: Filename → the §T10 reason the *sender* gave for not being able to read
    #: it, from a ``<name>.unreadable.<reason>`` marker. Keyed by the file's own
    #: name for the same reason :attr:`incomplete_files` is. A reason this build
    #: does not recognise is carried verbatim rather than mapped: preserving
    #: what a newer sender said is the whole point of the reason being in the
    #: filename. Permanent — nothing back-fills or tidies these away.
    unreadable_files: dict[str, str] = field(default_factory=dict)
    findings: tuple[Finding, ...] = ()

    @property
    def eligible(self) -> bool:
        """True when nothing found blocks ingestion."""
        return not any(f.severity == SEVERITY_ERROR for f in self.findings)

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == SEVERITY_ERROR)

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity == SEVERITY_WARNING)


def _read_transcript(path: Path) -> tuple[dict | None, list[str], list[Finding]]:
    """Return (session_start, terminal types in order, findings).

    Exactly two things are taken from the transcript: the ``session_start``
    event, which is where R5.1 says the source declaration lives, and the
    *types* of any terminal records. No other event is interpreted, and no
    field of a terminal record is read.
    """
    findings: list[Finding] = []
    start: dict | None = None
    terminals: list[str] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        # Distinct from `no_transcript` on purpose, and the distinction is the
        # whole point: a directory with no transcript is a start that failed
        # and never becomes ingestible, while a transcript this machine cannot
        # read right now may be readable after a remount or a mode change.
        # One code for both means a caller either retries the permanent case
        # forever or abandons the transient one.
        return (
            None,
            [],
            [
                Finding(
                    SEVERITY_ERROR,
                    "transcript_unreadable",
                    f"transcript.jsonl exists but could not be read: "
                    f"{exc.strerror or exc}",
                )
            ],
        )

    malformed = 0
    for raw_line in raw.splitlines():
        if not raw_line.strip():
            continue
        # Decoded per line rather than whole-file. `read_text()` fails on any
        # invalid UTF-8 anywhere in the file, so a single torn append landing
        # inside a multi-byte character would make an entire transcript
        # unreadable — and `UnicodeDecodeError` is a `ValueError`, so it does
        # not even land in the OSError branch above; it escapes the module.
        # A torn line should cost that line. agent-ios hit the same shape in
        # the iOS sweep, where the consequence was worse: unreadable became
        # "no terminal record", which is the branch that appends one.
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError:
            malformed += 1
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # A torn final append is the ordinary shape of a crash mid-write.
            # Counted and surfaced rather than raised: the events already
            # parsed remain true, and refusing the whole directory over a
            # partial trailing line would discard a recording to protect a
            # byte.
            malformed += 1
            continue
        if not isinstance(event, dict):
            malformed += 1
            continue
        kind = event.get("type")
        if kind == "session_start" and start is None:
            start = event
        elif kind in TERMINAL_TYPES:
            terminals.append(kind)

    if malformed:
        findings.append(
            Finding(
                SEVERITY_WARNING,
                "malformed_transcript_lines",
                f"{malformed} line(s) in transcript.jsonl did not parse as an event",
            )
        )
    return start, terminals, findings


def _marker_finding(session_dir: Path, recordings_dir: Path) -> Finding | None:
    """The ``.active`` marker's bearing on eligibility, if it has one.

    R5 clause 3 requires that no marker remain, so *presence* is what decides
    this — not liveness. The distinction matters because R5.1 describes a sweep
    that leaves the marker standing when its ``fsync`` failed, which produces a
    session that is permanently ineligible without being damaged. Reading the
    marker as "still recording" makes a receiver wait forever on an owner that
    died months ago.

    Liveness is still consulted, but only to word the finding honestly: R4 says
    a foreign PID is not evaluable here, so a foreign marker is reported as
    unknowable rather than as either alive or dead.
    """
    if not (session_dir / ".active").exists():
        return None
    liveness = active_marker_liveness(session_dir, recordings_dir)
    if liveness == LIVENESS_FOREIGN:
        note = (
            "the marker names another device, so whether its owner is still "
            "running is not evaluable here"
        )
    else:
        note = "the marker names this device"
    return Finding(
        SEVERITY_ERROR,
        "active_marker_present",
        f"an .active marker remains, so the session never closed on its "
        f"producer ({note})",
    )


#: Outcome of :func:`_size_of`: the file is genuinely not there.
_ABSENT = "absent"
#: Outcome of :func:`_size_of`: something is there but its length could not be
#: taken. Distinguished from ``_ABSENT`` because they call for opposite
#: responses — an absent declared source is a contract violation by the
#: producer, an unreadable one is a problem on this machine.
_UNREADABLE = "unreadable"


def _unreadable_marker(
    session_dir: Path, filename: str
) -> tuple[str | None, list[Finding]]:
    """The §T10 reason recorded for *filename*, and anything odd about it.

    Returns ``(reason, findings)``. A ``reason`` of ``None`` means no marker
    was left, which is the ordinary case and not a finding.

    An unrecognised reason is returned verbatim rather than mapped onto a known
    one. That is the point of putting it in the filename: a Mac that has never
    heard of the value still records that the file was unreadable and preserves
    what it was told, which is what §T3 requires for an unrecognised
    ``terminal_record_type`` and is not achievable by a marker whose value must
    be understood before it can be written.

    A malformed name is reported and *not* given a reason. §T10 reserves
    ``invalid`` for a receiver writing one, and substituting it here would be
    this reader manufacturing a specific claim about a recording out of a name
    it could not parse -- the same objection §T10 raises against sanitising,
    with the reader in the writer's seat. ``invalid`` is deliberately *not* a
    constant in this module: nothing here assigns it, and a reserved value is
    recognised the same way every other reason is -- carried verbatim. A
    consumer that needs to branch on it can name it when it exists.
    """
    findings: list[Finding] = []
    prefix = filename + UNREADABLE_MARKER_SUFFIX
    # ``iterdir`` rather than ``glob``: ``prefix`` is built from a filename the
    # *sender* chose, and ``glob`` reads ``[``, ``]``, ``*`` and ``?`` in a
    # pattern as syntax. ``audio[1].wav`` turns ``[1]`` into a character class,
    # matches nothing, and loses a marker sitting on disk -- reporting the file
    # as ordinarily missing, which is the single outcome §T10 exists to
    # prevent. Escaping the prefix would also close it; iterating removes the
    # pattern surface rather than relying on the escape being re-applied every
    # time this line is edited.
    #
    # Sorted so a directory holding more than one marker reports them in a
    # stable order rather than in readdir order, which varies by filesystem.
    try:
        markers = sorted(
            path for path in session_dir.iterdir() if path.name.startswith(prefix)
        )
    except OSError:
        # ``glob`` returned empty for a directory that is missing or cannot be
        # listed, and this module reports through findings rather than raising
        # -- ``inspect_session`` probes ``transcript.jsonl`` and reaches here
        # before anything has established the directory exists. Preserving the
        # empty result keeps that contract; the caller's own probe of the file
        # is what reports the condition.
        return None, findings
    if not markers:
        return None, findings

    if len(markers) > 1:
        # A conforming receiver writes one marker per file. Two mean two
        # different claims about the same recording, and picking either would
        # be choosing which to believe on no evidence.
        findings.append(
            Finding(
                SEVERITY_WARNING,
                "unreadable_marker_ambiguous",
                f"{filename} carries {len(markers)} unreadable markers "
                f"({', '.join(m.name for m in markers)}); no single reason "
                f"can be read from them",
            )
        )
        return None, findings

    marker = markers[0]
    reason = marker.name[len(prefix) :]
    if not reason.startswith(".") or not _VALID_REASON.match(reason[1:]):
        findings.append(
            Finding(
                SEVERITY_WARNING,
                "unreadable_marker_malformed",
                f"{marker.name} is not a well-formed unreadable marker, so "
                f"what it claims about {filename} cannot be read",
            )
        )
        return None, findings

    # §T10 specifies a zero-length marker. Content in one is a claim some
    # writer went out of its way to record, and dropping it silently is the
    # failure the marker exists to prevent, one level down.
    try:
        if marker.stat().st_size != 0:
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "unreadable_marker_not_empty",
                    f"{marker.name} should be zero-length but holds "
                    f"{marker.stat().st_size} bytes, which this reader does "
                    f"not interpret",
                )
            )
    except OSError:
        # The name carried the reason and the name is what was read. A marker
        # that cannot be stat'd does not cost the reason it already gave up.
        pass

    return reason[1:], findings


def _size_of(wav: Path) -> tuple[str, str] | tuple[None, int]:
    """Byte length of *wav*, as ``(problem, value)``.

    The two shapes are a union rather than ``tuple[str | None, int | str]`` so
    that narrowing on ``problem is None`` narrows the value with it. The looser
    signature needed an ``assert isinstance(value, int)`` at each call site to
    say the same thing, and ``assert`` is stripped under ``python -O``, which
    would let a diagnostic string flow into ``measured_bytes`` and surface as a
    type error somewhere downstream instead of here.

    A single ``stat()`` rather than ``is_file()`` followed by ``stat()``. The
    two-step reads more naturally and is wrong here: a receiver inspects a
    directory that arrived over a transfer, so a file materialising or
    vanishing between the two calls is ordinary rather than exotic, and the
    race surfaces as an unhandled ``FileNotFoundError`` escaping a module where
    every other failure becomes a :class:`Finding`. One syscall, one answer.

    A dangling symlink resolves to ``_ABSENT`` because ``stat()`` follows it,
    which is the honest reading: the declared file did not come across.
    """
    try:
        st = wav.stat()
    except FileNotFoundError:
        return _ABSENT, 0
    except OSError as exc:
        return _UNREADABLE, exc.strerror or str(exc)
    if not stat.S_ISREG(st.st_mode):
        # A directory or device node where a WAV should be. `st_size` would
        # return a number, and reporting it as a byte count would be a
        # measurement of something that is not the recording.
        return _UNREADABLE, "not a regular file"
    return None, st.st_size


@dataclass(frozen=True)
class _Measurement:
    """What one pass over the contract-named audio files found.

    A named record rather than the tuple this used to return: the §T10 reasons
    made it five positional values, and at five the call site stops documenting
    itself.
    """

    measured: dict[str, int]
    incomplete: tuple[str, ...]
    #: The source set actually found on disk.
    observed: tuple[str, ...]
    unreadable: dict[str, str]
    findings: list[Finding]


def _measure(
    session_dir: Path, sources: tuple[str, ...], *, defaulted: bool
) -> _Measurement:
    """Re-measure the contract-named audio files. The only path to a byte count.

    Both directions of R2's mismatch rule are checked here and neither side is
    repaired: a declared source with no file, and a file with no declared
    source. Both checks are skipped when *defaulted*, because a defaulted
    source set is the reader's own presumption rather than the producer's
    declaration — erroring when disk disagrees with it would be this reader
    inferring that the session had far audio and then treating its own
    inference as evidence of a fault, which is declared-never-inferred with the
    reader in the writer's seat. A measurement is still taken either way; only
    the *verdict* depends on whether anything was actually declared.

    Unreadability is reported regardless. It is a problem on this machine and
    says nothing about what the producer declared.
    """
    findings: list[Finding] = []
    measured: dict[str, int] = {}
    incomplete: list[str] = []
    observed: list[str] = []
    unreadable: dict[str, str] = {}

    # Iterated in R2's own order, so `observed` comes back as a subset of
    # ["near", "far"] in that order rather than in whatever order the
    # declaration happened to list.
    for source, filename in SOURCE_FILENAMES.items():
        declared = source in sources
        wav = session_dir / filename
        problem, value = _size_of(wav)
        reason, marker_findings = _unreadable_marker(session_dir, filename)
        findings.extend(marker_findings)
        if reason is not None:
            unreadable[filename] = reason

        if problem == _UNREADABLE:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "source_unreadable",
                    f"{filename} is present but could not be measured: {value}",
                )
            )
            continue

        if problem == _ABSENT:
            if reason is not None:
                # §T10: a file the sender could not read is declared with its
                # condition rather than dropped, and the session is ingested as
                # damaged rather than refused -- refusing it over one damaged
                # file would cost the user the hours of audio that are intact.
                # So this is a warning, not the `source_set_mismatch` error the
                # same absence would otherwise raise. Collapsing the two would
                # report the sender telling us the truth as the sender
                # breaking the contract, and only one of those is worth acting
                # on.
                findings.append(
                    Finding(
                        SEVERITY_WARNING,
                        "unreadable_at_sender",
                        f"{filename} was declared unreadable by the sender "
                        f"({reason}); the marker is permanent and nothing "
                        f"repairs it",
                    )
                )
            elif declared and not defaulted:
                findings.append(
                    Finding(
                        SEVERITY_ERROR,
                        "source_set_mismatch",
                        f"source {source!r} is declared in session_start but "
                        f"{filename} is not present",
                    )
                )
            continue

        if reason is not None:
            # §T10 has the receiver create the marker *instead of* the file.
            # Both present is two claims about one recording, and this reader
            # can see that they conflict but not which is true. Reported, with
            # both kept: the measurement below stands and the reason stays on
            # the report.
            findings.append(
                Finding(
                    SEVERITY_WARNING,
                    "unreadable_marker_contradicted",
                    f"{filename} is present and measurable, but a marker says "
                    f"the sender could not read it ({reason})",
                )
            )

        # Present and measurable. Recorded before any verdict: the report says
        # what is on disk, and suppressing the number for a file that is also
        # a mismatch would make the finding harder to act on than it needs to
        # be.
        measured[filename] = value
        observed.append(source)
        if segment_wav_is_incomplete(wav):
            incomplete.append(filename)
        if not declared and not defaulted:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "source_set_mismatch",
                    f"{filename} is present but {source!r} is not declared in "
                    f"session_start",
                )
            )

    return _Measurement(
        measured=measured,
        incomplete=tuple(incomplete),
        observed=tuple(observed),
        unreadable=unreadable,
        findings=findings,
    )


def inspect_session(session_dir: Path, recordings_dir: Path) -> IngestReport:
    """Inspect a transferred session directory. Reads only; never writes.

    Args:
        session_dir: The transferred directory, as received. Under
            ``docs/native/pairing-and-discovery.md`` §P7 this is routinely a
            *staged* directory outside the recordings root, because the
            receiver stages elsewhere and promotes by ``rename(2)``.
        recordings_dir: This Mac's recordings root, used only to resolve the
            local device id when evaluating an ``.active`` marker's ownership.
            Required rather than defaulted: ``active_marker_liveness()`` falls
            back to ``session_dir.parent``, which is a proxy for the device
            that holds only while a session sits in its home directory — and
            §P7 guarantees a staged one does not. Inheriting that default here
            would resolve this Mac's identity from the staging area, find no
            ``.device_id``, and report every marker as foreign. That is the
            same identity bug ``session.py`` already carries a warning about,
            and the argument exists so a caller states the device rather than
            inferring it from where a directory happens to sit.

    Returns:
        An :class:`IngestReport`. ``report.eligible`` is False when any finding
        blocks ingestion; the findings say why, and nothing is repaired.
    """
    findings: list[Finding] = []

    transcript = session_dir / "transcript.jsonl"
    if not transcript.is_file():
        reason, marker_findings = _unreadable_marker(session_dir, "transcript.jsonl")
        findings.extend(marker_findings)
        if reason is not None:
            # A third cause, and the module already split the other two: an
            # absent transcript is a start that failed and never becomes
            # ingestible, one this machine cannot read may be readable after a
            # remount. Neither is true here -- the session recorded, and the
            # *sender* could not read the file back. Reporting it as
            # `no_transcript` would blame the producer for a failed start that
            # did not happen; reporting it as `transcript_unreadable` would
            # blame this machine's storage for damage on another device, and
            # send a caller to remount a disk that is fine.
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "transcript_unreadable_at_sender",
                    f"transcript.jsonl was declared unreadable by the sender "
                    f"({reason}), so the session declares no sources and "
                    f"cannot be ingested; the audio, if any, is still on disk",
                )
            )
        else:
            # R5.1: a swept directory with a marker but no transcript is a start
            # that failed before it got that far. The sweep does not fabricate a
            # transcript, because a transcript whose only event is terminal would
            # dress a failed start as a session. Such a directory is never
            # transferable and never becomes so.
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "no_transcript",
                    "no transcript.jsonl: this is a start that failed before "
                    "recording began, and it never becomes ingestible",
                )
            )
        return IngestReport(
            session_dir=session_dir,
            unreadable_files=(
                {"transcript.jsonl": reason} if reason is not None else {}
            ),
            findings=tuple(findings),
        )

    start, terminals, transcript_findings = _read_transcript(transcript)
    findings.extend(transcript_findings)

    if start is None:
        findings.append(
            Finding(
                SEVERITY_ERROR,
                "no_session_start",
                "transcript.jsonl contains no session_start event, so the "
                "session's origin and source set were never declared",
            )
        )
        return IngestReport(session_dir=session_dir, findings=tuple(findings))

    if not terminals:
        findings.append(
            Finding(
                SEVERITY_ERROR,
                "no_terminal_record",
                "no session_metrics or session_abandoned event: the session "
                "was never closed on its producer",
            )
        )
    elif len(terminals) > 1:
        findings.append(
            Finding(
                SEVERITY_ERROR,
                "multiple_terminal_records",
                f"{len(terminals)} terminal records ({', '.join(terminals)}); "
                "R5 clause 2 admits exactly one",
            )
        )

    # R2: origin is keyed off producer.kind alone. `owner` names the component
    # that held the file handles and is free to diverge from the kind of device
    # — branching on it would be a second, drifting encoding of origin.
    producer = start.get("producer")
    declared_sources = start.get("sources")
    if not isinstance(producer, dict) or not isinstance(declared_sources, list):
        # R2 permits exactly one default and forbids applying it silently. It
        # is applied as a unit: a session_start carrying one field but not the
        # other is malformed rather than legacy, and treating it as legacy
        # would mean inventing whichever half is missing.
        producer = LEGACY_PRODUCER
        sources = LEGACY_SOURCES
        defaulted = True
        findings.append(
            Finding(
                SEVERITY_WARNING,
                "legacy_producer_default",
                "session_start declares no producer and no source set; "
                "applying the legacy default producer.kind='mac', "
                "sources=['near','far']",
            )
        )
    else:
        unknown = [s for s in declared_sources if s not in SOURCE_FILENAMES]
        if unknown:
            findings.append(
                Finding(
                    SEVERITY_ERROR,
                    "unknown_declared_source",
                    f"session_start declares source(s) this reader cannot map "
                    f"to a file: {', '.join(map(str, unknown))}",
                )
            )
        sources = tuple(s for s in declared_sources if s in SOURCE_FILENAMES)
        defaulted = False

    measurement = _measure(session_dir, sources, defaulted=defaulted)
    findings.extend(measurement.findings)
    if defaulted:
        # R2: a legacy session's real source set is *observed*, not defaulted.
        # The default decides what to go looking for; disk decides what the
        # session actually had. `sources_defaulted` keeps the two provenances
        # distinguishable on the report.
        sources = measurement.observed

    marker = _marker_finding(session_dir, recordings_dir)
    if marker is not None:
        findings.append(marker)

    report = IngestReport(
        session_dir=session_dir,
        session_id=start.get("session_id"),
        started_at=start.get("timestamp"),
        producer_kind=producer.get("kind"),
        device_id=producer.get("device_id"),
        sources=sources,
        sources_defaulted=defaulted,
        terminal_kind=terminals[0] if terminals else None,
        measured_bytes=measurement.measured,
        incomplete_files=measurement.incomplete,
        unreadable_files=measurement.unreadable,
        findings=tuple(findings),
    )
    log.info(
        "Inspected %s: eligible=%s producer=%s findings=%s",
        session_dir.name,
        report.eligible,
        report.producer_kind,
        [f.code for f in report.findings] or "none",
    )
    return report
