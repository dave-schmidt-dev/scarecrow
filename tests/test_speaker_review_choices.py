"""Recording-local choices survive sequential review without enrolling guesses."""

from types import SimpleNamespace

from scarecrow.diarizer import save_segment_overrides
from scarecrow.runtime_protocol import DecisionKind, DecisionResult
from scarecrow.speaker_review import review_speakers_with_decisions
from scarecrow.speaker_review_choices import named_choices, recording_names
from tests._speaker_review_support import _make_library, _make_two_cluster_session


def test_accepted_name_is_offered_on_next_cluster(tmp_path):
    events = _make_two_cluster_session(tmp_path)
    options_seen = []

    def decide(kind, prompt, *, request_id, options, context):
        options_seen.append(options)
        return DecisionResult(request_id, DecisionKind(kind), "Ada")

    assert review_speakers_with_decisions(
        tmp_path,
        1,
        events,
        request_decision=decide,
        library=_make_library(tmp_path),
        remember=False,
    )
    assert options_seen == [("skip",), ("skip", "Ada")]


def test_unaccepted_name_is_not_offered(tmp_path):
    events = _make_two_cluster_session(tmp_path)
    options_seen = []

    def decide(kind, prompt, *, request_id, options, context):
        options_seen.append(options)
        return DecisionResult(
            request_id, DecisionKind(kind), "Not approved", accepted=False
        )

    assert not review_speakers_with_decisions(
        tmp_path,
        1,
        events,
        request_decision=decide,
        library=_make_library(tmp_path),
        remember=False,
    )
    assert options_seen == [("skip",), ("skip",)]


def test_saved_names_are_recording_local_and_projection_takes_precedence(tmp_path):
    save_segment_overrides(tmp_path, {"1": {"SPEAKER_00": "Legacy Ada"}})
    ctx = SimpleNamespace(
        session_dir=tmp_path, pairs=[(1, "SPEAKER_00")], projection=None
    )
    assert recording_names(ctx) == ["Legacy Ada"]
    ctx.projection = {
        "effective_mapping": {
            "a": {"name": "Ada", "provenance": "human"},
            "b": {"name": "Guess", "provenance": "live_detect"},
        },
        "entry_voice_overrides": {"line-2": {"name": "Bea", "provenance": "human"}},
        "effective_transcript": [
            {
                "speaker": "Casey",
                "parent_entry_id": "line-3",
                "source_start": 0,
                "source_end": 5,
            },
            {"speaker": "Automatic", "entry_id": "line-4"},
        ],
    }
    assert recording_names(ctx) == ["Ada", "Bea", "Casey"]
    other = tmp_path / "other"
    other.mkdir()
    ctx.session_dir, ctx.projection = other, None
    assert recording_names(ctx) == []


def test_choices_deduplicate_and_exclude_placeholders():
    assert named_choices(
        [" Ada ", "ada", "Bea", "skip", "Speaker 2", "SPEAKER_00", None]
    ) == ["Ada", "Bea"]
