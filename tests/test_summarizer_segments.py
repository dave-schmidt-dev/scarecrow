"""Every frozen segment is consumed; raw segment files remain protected."""

from scarecrow.summarizer import (
    _extract_segment_events,
    _fmt_duration,
    _summarize_events,
    summarize_session,
    summarize_session_segments,
)
from scarecrow.summarizer.generation import admit_generation
from scarecrow.summarizer.requests import RequestJournal
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def test_fmt_duration_zero() -> None:
    assert _fmt_duration(0) == "0s"


def test_fmt_duration_sub_minute() -> None:
    assert _fmt_duration(45) == "45s"


def test_fmt_duration_exactly_one_minute() -> None:
    assert _fmt_duration(60) == "1 min"


def test_fmt_duration_minutes() -> None:
    assert _fmt_duration(2520) == "42 min"


def test_fmt_duration_hours() -> None:
    assert _fmt_duration(3900) == "1h 5m"


def test_fmt_duration_exactly_one_hour() -> None:
    assert _fmt_duration(3600) == "1h 0m"


def test_stale_segment_count_cannot_truncate_snapshot_or_context(tmp_path, monkeypatch):
    monkeypatch.setattr("scarecrow.summarizer.summarize_session", summarize_session)
    store, session, job = synthetic(tmp_path, segments=True)
    admission = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="segments",
        context_budget=4096,
        context="frozen permanent",
        task_guidance="frozen task",
    )
    owner = ExistingOwner(
        FakeCompletion(
            outputs=["## Summary\nfirst", "## Summary\nsecond", "## Summary\ncombined"]
        )
    )
    original = (session / "summary_seg1.md").read_bytes()
    result = summarize_session_segments(
        session, 1, store=store, admission=admission, owner=owner, pdf_adapter=fake_pdf
    )
    assert result == session / "summary_versions/segments/summary.md"
    assert len(owner.llm.calls) == 3
    assert all(
        "frozen permanent" in call["messages"][0]["content"] for call in owner.llm.calls
    )
    assert "first" in owner.llm.calls[-1]["messages"][1]["content"]
    assert "second" in owner.llm.calls[-1]["messages"][1]["content"]
    records = RequestJournal(session / "summary_requests/segments.jsonl").read()
    assert [r["request"]["phase"] for r in records if r["kind"] == "request"] == [
        "segment-0",
        "segment-1",
        "synthesis",
    ]
    assert (session / "summary_seg1.md").read_bytes() == original
    assert not (session / "summary_seg2.md").exists()


def test_split_never_discards_actual_tail_and_old_write_seam_is_closed(tmp_path):
    events = [{"text": "first"}, {"type": "segment_boundary"}, {"text": "tail"}]
    assert _extract_segment_events(events, 1) == [[events[0]], [events[2]]]

    class Forbidden:
        def generate(self, *args):
            raise AssertionError("unadmitted call")

    path = tmp_path / "summary_seg1.md"
    path.write_bytes(b"protected")
    assert _summarize_events(tmp_path, events, path.name, Forbidden()) == (None, "")
    assert path.read_bytes() == b"protected"
