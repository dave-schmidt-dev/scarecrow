"""Unit tests for scarecrow.speaker_recall."""

from __future__ import annotations

import json
from pathlib import Path

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session(
    base: Path,
    name: str,
    *,
    speakers_json: dict | None = None,
    speakers_note: str | None = None,
) -> Path:
    """Create a minimal fake session directory.

    Args:
        base: Parent recordings directory.
        name: Directory name (e.g. ``"2026-01-15_10-00-00_itn260-week1"``).
        speakers_json: If given, written as ``speakers.json`` with the
            standard ``{"version":1,"mappings":{...}}`` envelope.
        speakers_note: If given, a SPEAKERS note event is appended to
            ``transcript.jsonl``.  Pass ``""`` for an empty /sp note.
    """
    d = base / name
    d.mkdir(parents=True)

    # Always write a minimal transcript so transcript.jsonl exists
    events: list[dict] = [
        {
            "type": "session_start",
            "schema_version": 1,
            "timestamp": "2026-01-15T10:00:00",
        },
    ]
    if speakers_note is not None:
        events.append(
            {
                "type": "note",
                "tag": "SPEAKERS",
                "elapsed": 10,
                "timestamp": "2026-01-15T10:00:10",
                "text": speakers_note,
            }
        )
    events.append({"type": "session_end", "timestamp": "2026-01-15T10:01:00"})

    transcript = d / "transcript.jsonl"
    transcript.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    if speakers_json is not None:
        sj = d / "speakers.json"
        sj.write_text(
            json.dumps({"version": 1, "mappings": speakers_json}), encoding="utf-8"
        )

    return d


# ---------------------------------------------------------------------------
# _extract_tag
# ---------------------------------------------------------------------------


class TestExtractTag:
    from scarecrow.speaker_recall import _extract_tag

    def _tag(self, name: str) -> str | None:
        from scarecrow.speaker_recall import _extract_tag

        return _extract_tag(Path(f"/tmp/{name}"))

    def test_slug_with_hyphen_returns_leading_segment(self) -> None:
        assert self._tag("2026-01-15_10-00-00_itn260-week3") == "itn260"

    def test_slug_without_hyphen_returns_whole_slug(self) -> None:
        assert self._tag("2026-01-15_10-00-00_itn260") == "itn260"

    def test_no_slug_returns_none(self) -> None:
        assert self._tag("2026-01-15_10-00-00") is None

    def test_trailing_underscore_only_returns_none(self) -> None:
        # Edge: name is exactly 19 chars + underscore but no slug text
        assert self._tag("2026-01-15_10-00-00_") is None

    def test_tag_is_lowercased(self) -> None:
        assert self._tag("2026-01-15_10-00-00_ITN260-Week3") == "itn260"

    def test_multiple_hyphens_uses_first_segment(self) -> None:
        assert self._tag("2026-01-15_10-00-00_eng101-lab-final") == "eng101"

    def test_short_name_returns_none(self) -> None:
        # Name shorter than timestamp prefix — no slug possible
        assert self._tag("2026-01-15") is None


# ---------------------------------------------------------------------------
# recall_speaker_hint — no-match cases
# ---------------------------------------------------------------------------


class TestRecallSpeakerHintNoMatch:
    def test_no_tag_returns_none(self, tmp_path: Path) -> None:
        """Current session with no slug → None immediately."""
        from scarecrow.speaker_recall import recall_speaker_hint

        current = _make_session(tmp_path, "2026-01-15_10-00-00")
        assert recall_speaker_hint(tmp_path, current) is None

    def test_no_matching_sibling_returns_none(self, tmp_path: Path) -> None:
        """No prior sessions with the same class tag → None."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(tmp_path, "2026-01-14_10-00-00_eng201-week1")
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        assert recall_speaker_hint(tmp_path, current) is None

    def test_only_current_session_exists_returns_none(self, tmp_path: Path) -> None:
        """Only the current session in base_dir → None."""
        from scarecrow.speaker_recall import recall_speaker_hint

        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week1")
        assert recall_speaker_hint(tmp_path, current) is None

    def test_matching_session_but_no_speakers_returns_none(
        self, tmp_path: Path
    ) -> None:
        """Prior session exists but has no speaker data → None."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(tmp_path, "2026-01-14_10-00-00_itn260-week1")  # no speakers
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        assert recall_speaker_hint(tmp_path, current) is None

    def test_matching_session_with_empty_sp_note_returns_none(
        self, tmp_path: Path
    ) -> None:
        """Prior session has a bare /sp note (no names) → not useful, returns None."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(tmp_path, "2026-01-14_10-00-00_itn260-week1", speakers_note="")
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        assert recall_speaker_hint(tmp_path, current) is None


# ---------------------------------------------------------------------------
# recall_speaker_hint — speakers.json preferred over raw note
# ---------------------------------------------------------------------------


class TestRecallSpeakerHintSpeakersJson:
    def test_speakers_json_returned_as_sys_channel(self, tmp_path: Path) -> None:
        """speakers.json names are assigned to sys: channel, multi-word names quoted."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_json={"SPEAKER_00": "Dr. Smith", "SPEAKER_01": "Jane"},
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        # Multi-word name is double-quoted so it round-trips; single word is bare.
        assert hint == '/sp sys:"Dr. Smith",Jane'

    def test_speakers_json_preferred_over_raw_note(self, tmp_path: Path) -> None:
        """speakers.json wins even when a raw /sp note also exists."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_json={"SPEAKER_00": "FromJson"},
            speakers_note="mic:Dave sys:FromNote",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        assert "FromJson" in hint
        assert "FromNote" not in hint

    def test_empty_speakers_json_mappings_falls_back_to_note(
        self, tmp_path: Path
    ) -> None:
        """speakers.json with only blank values → fall back to transcript note."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_json={"SPEAKER_00": ""},
            speakers_note="sys:Johnson",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        assert "Johnson" in hint

    def test_prior_slug_in_return_value(self, tmp_path: Path) -> None:
        """The returned prior_slug must be the matched session's directory name."""
        from scarecrow.speaker_recall import recall_speaker_hint

        prior_name = "2026-01-14_10-00-00_itn260-week1"
        _make_session(tmp_path, prior_name, speakers_json={"SPEAKER_00": "Dr. Smith"})
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        _, prior_slug = result
        assert prior_slug == prior_name


# ---------------------------------------------------------------------------
# recall_speaker_hint — raw /sp note fallback
# ---------------------------------------------------------------------------


class TestRecallSpeakerHintRawNote:
    def test_raw_sys_note_preserved(self, tmp_path: Path) -> None:
        """sys: channel from raw /sp note is preserved in the hint."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_note="sys:Dr. Smith",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        assert hint == "/sp sys:Dr. Smith"

    def test_raw_mic_and_sys_note_preserved(self, tmp_path: Path) -> None:
        """mic: and sys: channel structure is preserved in the hint."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_note="mic:Dave sys:Dr. Smith,Jane",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        assert "mic:Dave" in hint
        assert "sys:Dr. Smith,Jane" in hint

    def test_raw_bare_names_preserved_verbatim(self, tmp_path: Path) -> None:
        """Bare names (no prefix) in a prior /sp note are returned verbatim.

        The raw note text ``"Dave Sarah"`` comes back as ``/sp Dave Sarah``.
        parse_speakers_note treats bare names as mic speakers, so the hint
        will correctly populate mic_speakers when the user presses Enter again.
        """
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_note="Dave Sarah",  # bare names — returned verbatim
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        assert "Dave" in hint
        assert "Sarah" in hint
        # The hint is ready to parse: parse_speakers_note treats bare names as mic
        from scarecrow.diarizer import parse_speakers_note

        info = parse_speakers_note(hint[len("/sp ") :])
        assert "Dave" in info.mic_speakers
        assert "Sarah" in info.mic_speakers


# ---------------------------------------------------------------------------
# recall_speaker_hint — newest-wins selection
# ---------------------------------------------------------------------------


class TestRecallSpeakerHintNewestWins:
    def test_newest_session_wins(self, tmp_path: Path) -> None:
        """The most recent matching session is used, not the oldest."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-10_10-00-00_itn260-week1",
            speakers_note="sys:OldInstructor",
        )
        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week2",
            speakers_note="sys:NewInstructor",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week3")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        assert "NewInstructor" in hint
        assert "OldInstructor" not in hint

    def test_skips_empty_and_uses_next_newest(self, tmp_path: Path) -> None:
        """Newest session with no speakers → skip to next oldest that has names."""
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-10_10-00-00_itn260-week1",
            speakers_note="sys:Johnson",
        )
        # Newer but has no speaker data
        _make_session(tmp_path, "2026-01-14_10-00-00_itn260-week2")  # no speakers
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week3")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, prior_slug = result
        assert "Johnson" in hint
        assert "week1" in prior_slug

    def test_current_session_excluded(self, tmp_path: Path) -> None:
        """The current session is never selected as a recall source."""
        from scarecrow.speaker_recall import recall_speaker_hint

        current = _make_session(
            tmp_path,
            "2026-01-15_10-00-00_itn260-week2",
            speakers_note="sys:ShouldNotRecall",
        )
        assert recall_speaker_hint(tmp_path, current) is None

    def test_future_session_excluded_uses_prior(self, tmp_path: Path) -> None:
        """A later-timestamped same-tag session is ignored; only prior wins.

        Recall must pick the most recent session that started *before* the
        current one — not merely the newest matching directory on disk.
        """
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week2",
            speakers_note="sys:PriorInstructor",
        )
        # A future session (e.g. reprocessing an older recording out of order).
        _make_session(
            tmp_path,
            "2026-01-16_10-00-00_itn260-week4",
            speakers_note="sys:FutureInstructor",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week3")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, prior_slug = result
        assert "PriorInstructor" in hint
        assert "FutureInstructor" not in hint
        assert "week2" in prior_slug


# ---------------------------------------------------------------------------
# Round-trip: hint string parses correctly via diarizer.parse_speakers_note
# ---------------------------------------------------------------------------


class TestHintRoundTrip:
    def test_speakers_json_single_word_names_round_trip(self, tmp_path: Path) -> None:
        """sys: hint from speakers.json round-trips through parse_speakers_note.

        Single-word names need no quoting; the multi-word case is covered by
        ``test_speakers_json_multiword_names_round_trip`` below.
        """
        from scarecrow.diarizer import parse_speakers_note
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_json={"SPEAKER_00": "Johnson", "SPEAKER_01": "Jane"},
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        # Strip the "/sp " prefix to get the args portion
        args = hint[len("/sp ") :]
        info = parse_speakers_note(args)
        assert set(info.sys_speakers) == {"Johnson", "Jane"}
        assert info.mic_speakers == []

    def test_raw_note_single_word_names_round_trip(self, tmp_path: Path) -> None:
        """mic:/sys: hint from raw note round-trips through parse_speakers_note.

        Single-word names only — the parser splits on whitespace.
        """
        from scarecrow.diarizer import parse_speakers_note
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_note="mic:Dave sys:Johnson,Jane",
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        args = hint[len("/sp ") :]
        info = parse_speakers_note(args)
        assert info.mic_speakers == ["Dave"]
        assert set(info.sys_speakers) == {"Johnson", "Jane"}

    def test_speakers_json_multiword_names_round_trip(self, tmp_path: Path) -> None:
        """Multi-word speakers.json names round-trip exactly through the parser.

        This is the end-to-end proof that the prior "Dr. Smith" caveat is
        fully resolved: the recall helper quotes the name, and parse_speakers_note
        recovers it intact — no edit needed before the second Enter.
        """
        from scarecrow.diarizer import parse_speakers_note
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_json={"SPEAKER_00": "Dr. Smith", "SPEAKER_01": "Prof Lee"},
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        args = hint[len("/sp ") :]
        info = parse_speakers_note(args)
        assert set(info.sys_speakers) == {"Dr. Smith", "Prof Lee"}
        assert info.mic_speakers == []

    def test_raw_note_quoted_multiword_round_trips(self, tmp_path: Path) -> None:
        """A raw /sp note already containing quoted multi-word names round-trips."""
        from scarecrow.diarizer import parse_speakers_note
        from scarecrow.speaker_recall import recall_speaker_hint

        _make_session(
            tmp_path,
            "2026-01-14_10-00-00_itn260-week1",
            speakers_note='mic:Dave sys:"Dr. Smith",Jane',
        )
        current = _make_session(tmp_path, "2026-01-15_10-00-00_itn260-week2")
        result = recall_speaker_hint(tmp_path, current)
        assert result is not None
        hint, _ = result
        # Raw note path is verbatim — the quotes the user typed are preserved.
        assert hint == '/sp mic:Dave sys:"Dr. Smith",Jane'
        info = parse_speakers_note(hint[len("/sp ") :])
        assert info.mic_speakers == ["Dave"]
        assert set(info.sys_speakers) == {"Dr. Smith", "Jane"}


# ---------------------------------------------------------------------------
# _quote_name unit tests
# ---------------------------------------------------------------------------


class TestQuoteName:
    def test_plain_name_unquoted(self) -> None:
        from scarecrow.speaker_recall import _quote_name

        assert _quote_name("Jane") == "Jane"

    def test_space_name_quoted(self) -> None:
        from scarecrow.speaker_recall import _quote_name

        assert _quote_name("Dr. Smith") == '"Dr. Smith"'

    def test_comma_name_quoted(self) -> None:
        from scarecrow.speaker_recall import _quote_name

        # A name with a comma must be quoted (else it would split into two names)
        assert _quote_name("Smith, Jr") == '"Smith, Jr"'

    def test_embedded_quote_doubled(self) -> None:
        from scarecrow.speaker_recall import _quote_name

        assert _quote_name('Big "Doc"') == '"Big ""Doc"""'


# ---------------------------------------------------------------------------
# Bounded scan
# ---------------------------------------------------------------------------


def test_scan_is_bounded_and_reports_that_it_did_not_finish(tmp_path, monkeypatch):
    """A slow library scan gives up instead of stalling the bridge reader.

    ``recall_speaker_hint`` runs inline on the native bridge's socket reader
    thread, so an unbounded scan over a large library stops heartbeats being
    answered and the Mac client tears the bridge down as unresponsive.  The
    deadline turns that into a bounded, reportable failure.
    """
    import time

    from scarecrow import speaker_recall

    base = tmp_path / "recordings"
    base.mkdir()
    for index in range(6):
        _make_session(
            base,
            f"2026-01-1{index}_09-00-00_itn260-week{index}",
            speakers_note="mic:Dave",
        )
    current = base / "2026-02-01_10-00-00_itn260-live"
    current.mkdir()

    scanned: list[Path] = []

    def _slow(session_dir: Path):
        scanned.append(session_dir)
        time.sleep(0.05)
        return None  # never a usable hint, so every candidate is visited

    monkeypatch.setattr(speaker_recall, "_hint_for_session", _slow)
    monkeypatch.setattr(speaker_recall, "RECALL_SCAN_DEADLINE", 0.12)

    started = time.monotonic()
    try:
        speaker_recall.recall_speaker_hint(base, current)
    except speaker_recall.RecallScanTimeoutError as exc:
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, "the scan ran well past its deadline"
        assert 0 < exc.scanned < 6
        assert exc.candidates == 6
    else:
        raise AssertionError("an over-deadline scan must not report a clean miss")


def test_a_scan_that_finishes_in_time_never_reports_a_timeout(tmp_path):
    """The deadline must not turn an ordinary library into a failure."""
    from scarecrow import speaker_recall

    base = tmp_path / "recordings"
    base.mkdir()
    _make_session(base, "2026-01-10_09-00-00_itn260-week1", speakers_note="mic:Dave")
    current = base / "2026-02-01_10-00-00_itn260-live"
    current.mkdir()

    assert speaker_recall.recall_speaker_hint(base, current) == (
        "/sp mic:Dave",
        "2026-01-10_09-00-00_itn260-week1",
    )
