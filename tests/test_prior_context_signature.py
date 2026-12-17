"""Signatures, scoring and the candidate scan (FEAT-PRIOR-CONTEXT P1)."""

from __future__ import annotations

import json
import os
import threading

import pytest

from scarecrow.prior_context import library, signature
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.scoring import (
    Match,
    Participant,
    Profile,
    rank,
    score,
)
from scarecrow.prior_context.signature import signature_for
from scarecrow.prior_context.title import recording_date, recording_title
from tests._prior_context_support import BUDGET_LINES, make_recording, store_for

NOW = "2026-10-20_10-00-00"


def _corpus(root):
    related = make_recording(
        root,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        lines=BUDGET_LINES,
        context="Launch budget vendors",
        summary="We reviewed the launch budget. The vendor quote is pending.",
        points=("Freeze the vendor list",),
        tasks=(("(Ana) Get the vendor quote", False), ("Old done task", True)),
    )
    unrelated = make_recording(
        root,
        "2026-10-11_09-00-00_garden",
        title="Garden club",
        lines=[("Cara Lin", "Tomatoes need more sun this season.")],
        summary="Garden planning.",
    )
    same_speaker = make_recording(
        root,
        "2026-10-12_09-00-00_hiring",
        title="Hiring plan",
        lines=[
            ("Ana Ruiz", "We interview three engineers next week."),
            ("Ben Ode", "Engineers should pair on the interview loop."),
        ],
        summary="Hiring discussion.",
    )
    current = make_recording(
        root,
        NOW + "_launch-budget-follow-up",
        title="Launch budget follow-up",
        lines=BUDGET_LINES,
        context="Vendor quote for launch",
    )
    return related, unrelated, same_speaker, current


def test_title_accessor_order(tmp_path):
    named = make_recording(tmp_path, "2026-10-01_10-00-00_dir-slug", title="Named")
    assert recording_title(named) == "Named"
    slug = make_recording(tmp_path, "2026-10-02_10-00-00_dir-slug-2")
    assert recording_title(slug) == "dir slug"
    renamed = make_recording(
        tmp_path,
        "2026-10-03_10-00-00",
        extra_events=({"type": "session_renamed", "name": "Renamed"},),
    )
    assert recording_title(renamed) == "Renamed"
    assert recording_title(make_recording(tmp_path, "2026-10-04_10-00-00")) == ""
    assert recording_date(named) == "2026-10-01"


def test_deleted_name_annotation_falls_back(tmp_path):
    path = make_recording(
        tmp_path,
        "2026-10-01_10-00-00_slug",
        title="Gone",
        extra_events=(
            {"type": "annotation_delete", "annotation_id": "n1", "operation_id": "o"},
        ),
    )
    assert recording_title(path) == "slug"


def test_signature_from_effective_snapshot(tmp_path):
    related, *_ = _corpus(tmp_path)
    result = signature_for(store_for(tmp_path), related)
    assert result.recording_key == recording_key(related)
    assert result.title == "Launch budget review"
    assert result.date == "2026-10-10"
    assert {p.name for p in result.profile.participants} == {"ana ruiz", "ben ode"}
    assert "budget" in result.profile.transcript_keywords
    assert "vendors" in result.profile.context_keywords
    assert result.decisions == ("Freeze the vendor list",)
    assert result.open_tasks == ("(Ana) Get the vendor quote",)
    assert "We reviewed the launch budget." in result.passages
    assert result.projection_digest


def test_owner_and_placeholder_speakers_are_not_participants(tmp_path):
    path = make_recording(
        tmp_path,
        "2026-10-01_10-00-00",
        lines=[
            ("Dave", "hello"),
            ("Speaker 2", "hi"),
            ("SPEAKER_01", "x"),
            ("Ana", "y"),
        ],
        owners=("Dave",),
    )
    result = signature_for(store_for(tmp_path), path)
    assert [p.name for p in result.profile.participants] == ["ana"]


@pytest.mark.parametrize("with_legacy", [False, True], ids=["new-only", "combined"])
def test_configured_mic_owner_does_not_create_prior_similarity(tmp_path, with_legacy):
    owners = (" DAVE ",) if with_legacy else ()
    related = make_recording(
        tmp_path,
        "2026-10-20_10-00-00_related",
        title="Quarterly vendor review",
        lines=[("Dave", "orchard lantern cobalt")],
        owners=owners,
    )
    current = make_recording(
        tmp_path,
        "2026-10-21_10-00-00_current",
        title="Quarterly vendor review",
        lines=[("Dave", "marble river violet")],
        owners=owners,
    )
    for path in (related, current):
        events = [
            json.loads(line)
            for line in (path / "transcript.jsonl").read_text().splitlines()
        ]
        events[0]["mic_speaker_default_identity"] = " DAVE "
        path.joinpath("transcript.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in events)
        )

    store = store_for(tmp_path)
    related_profile = signature_for(store, related).profile
    current_profile = signature_for(store, current).profile
    assert not related_profile.participants
    assert not current_profile.participants
    match = score(current_profile, related_profile)
    assert match.score == pytest.approx(0.25)
    assert match.families == ("title",)
    assert not match.suggested


def test_removed_lines_are_excluded(tmp_path):
    path = make_recording(
        tmp_path,
        "2026-10-01_10-00-00",
        lines=[(None, "keep budget"), (None, "secretword appears here")],
    )
    store = store_for(tmp_path)
    doc = store.load_document(path.name)
    target = next(e for e in doc.entries if "secretword" in e.text)
    store.apply_edits(
        path.name,
        edits=[
            {
                "entry_id": target.entry_id,
                "expected_digest": target.source_digest,
                "text": target.text,
                "is_deleted": True,
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="remove-1",
    )
    result = signature_for(store, path)
    assert "secretword" not in result.profile.transcript_keywords
    assert "budget" in result.profile.transcript_keywords


def test_cache_is_reused_then_recomputed_on_change(tmp_path, monkeypatch):
    related, *_ = _corpus(tmp_path)
    store = store_for(tmp_path)
    first = signature_for(store, related)
    assert (related / signature.FILENAME).exists()
    calls = []
    original = signature.compute
    monkeypatch.setattr(
        signature, "compute", lambda *a, **k: calls.append(1) or original(*a, **k)
    )
    assert signature_for(store, related) == first
    assert calls == []
    summary = related / "summary.md"
    summary.write_text(summary.read_text().replace("Freeze", "Thaw"))
    stat = summary.stat()
    os.utime(summary, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
    assert signature_for(store, related).decisions == ("Thaw the vendor list",)
    assert calls == [1]


def test_corrupt_cache_is_recomputed(tmp_path):
    related, *_ = _corpus(tmp_path)
    (related / signature.FILENAME).write_text("{bad")
    assert signature_for(store_for(tmp_path), related).title


def test_unknown_transcript_keys_are_ignored(tmp_path):
    path = make_recording(
        tmp_path,
        "2026-10-01_10-00-00",
        title="Budget",
        extra_events=(
            {"type": "transcript", "text": "budget talk", "turn_position": [1, 2]},
            {"type": "future_event", "payload": {"x": 1}},
        ),
    )
    assert signature_for(store_for(tmp_path), path).title == "Budget"


def test_signature_hook_never_raises(tmp_path, caplog):
    path = make_recording(tmp_path, "2026-10-01_10-00-00")

    class Broken:
        recordings_root = tmp_path

        def validate_address(self, _):
            raise RuntimeError("synthetic")

    signature.write_after_release(path, Broken())
    signature.write_after_release(path, None)
    assert not (path / signature.FILENAME).exists()


def test_scoring_related_beats_unrelated_and_same_speaker(tmp_path):
    related, unrelated, same_speaker, current = _corpus(tmp_path)
    store = store_for(tmp_path)
    query = _live_profile(store, current)
    by_path = {
        p: signature_for(store, p).profile for p in (related, unrelated, same_speaker)
    }
    assert score(query, by_path[related]).suggested
    assert not score(query, by_path[unrelated]).suggested
    assert score(query, by_path[unrelated]).score == 0
    same = score(query, by_path[same_speaker])
    assert "participants" in same.families
    assert not same.suggested


def test_one_family_alone_never_suggests():
    people = (Participant("ana"), Participant("ben"))
    match = score(Profile(participants=people), Profile(participants=people))
    assert match.score == pytest.approx(0.40)
    assert match.families == ("participants",)
    assert not match.suggested
    title = score(
        Profile(participants=people, title_tokens=("budget",)),
        Profile(participants=people, title_tokens=("budget",)),
    )
    assert title.suggested and title.score == pytest.approx(0.65)


def test_person_id_wins_over_name():
    assert Participant("ana", "p1").matches(Participant("anna", "p1"))
    assert not Participant("ana", "p1").matches(Participant("ana", "p2"))
    assert Participant("ana").matches(Participant("ana", "p2"))


def test_rank_is_deterministic_and_skips_excluded():
    people = (Participant("ana"),)
    strong = Profile(participants=people, title_tokens=("budget",))
    candidates = [("rk:" + c * 64, strong) for c in "abc"]
    ranked = rank(strong, candidates, exclude={"rk:" + "b" * 64})
    assert [key for key, _ in ranked] == ["rk:" + "a" * 64, "rk:" + "c" * 64]
    assert all(isinstance(m, Match) for _, m in ranked)


def _live_profile(store, path):
    return signature_for(store, path).profile


def test_scan_suggests_related_only(tmp_path):
    related, _, _, current = _corpus(tmp_path)
    store = store_for(tmp_path)
    result = library.suggest(store, current, _live_profile(store, current))
    assert result.complete
    assert [s.key for s in result.suggestions] == [recording_key(related)]
    assert result.suggestions[0].address == related.name


def test_denied_pair_is_never_resuggested(tmp_path):
    related, _, _, current = _corpus(tmp_path)
    store = store_for(tmp_path)
    result = library.suggest(
        store,
        current,
        _live_profile(store, current),
        exclude=frozenset({recording_key(related)}),
    )
    assert result.suggestions == ()


@pytest.mark.parametrize(
    "state", ["active", "unfinished", "trashed", "moving", "later"]
)
def test_unavailable_candidates_are_excluded(tmp_path, state):
    related, _, _, current = _corpus(tmp_path)
    store = store_for(tmp_path)
    query = _live_profile(store, current)
    if state == "active":
        (related / ".active").write_text("{}")
    elif state == "unfinished":
        transcript = related / "transcript.jsonl"
        lines = transcript.read_text().splitlines()[:-1]
        transcript.write_text("\n".join(lines) + "\n")
    elif state == "trashed":
        original = store.trash_fence.check
        store.trash_fence.check = lambda address: (
            _raise(address) if address == related.name else original(address)
        )
    elif state == "moving":
        (tmp_path / ".handoff").mkdir()
        (tmp_path / ".handoff" / f"{related.name}.json").write_text("{}")
    elif state == "later":
        related.rename(tmp_path / "2026-10-21_09-00-00_launch-budget")
    result = library.suggest(store, current, query)
    assert result.suggestions == ()


def _raise(_address):
    raise RuntimeError("synthetic trash quarantine")


def test_pool_is_bounded_by_days_and_count(tmp_path, monkeypatch):
    current = make_recording(tmp_path, NOW)
    make_recording(tmp_path, "2026-07-01_09-00-00")  # older than 90 days
    for day in range(1, 6):
        make_recording(tmp_path, f"2026-10-{day:02d}_09-00-00")
    monkeypatch.setattr(library, "POOL_MAX", 3)
    names = [p.name for p in library.pool(tmp_path, current)]
    assert names == [f"2026-10-0{d}_09-00-00" for d in (5, 4, 3)]


def test_scan_respects_deadline(tmp_path):
    _corpus(tmp_path)
    current = tmp_path / (NOW + "_launch-budget-follow-up")
    store = store_for(tmp_path)
    query = _live_profile(store, current)
    ticks = iter(range(1000))
    result = library.suggest(
        store, current, query, deadline_s=1.5, clock=lambda: next(ticks)
    )
    assert not result.complete


def test_resolve_follows_rename(tmp_path):
    related, *_ = _corpus(tmp_path)
    store = store_for(tmp_path)
    key = recording_key(related)
    assert library.resolve(store, key, related.name) == related
    moved = related.rename(tmp_path / "2026-10-10_09-00-00_renamed")
    assert library.resolve(store, key, related.name) == moved
    assert library.resolve(store, "rk:" + "f" * 64, "") is None


def test_scan_does_not_block_on_a_locked_recording(tmp_path):
    related, _, _, current = _corpus(tmp_path)
    store = store_for(tmp_path)
    query = _live_profile(store, current)
    held, release = threading.Event(), threading.Event()

    def hold():
        with store._lock_session(related, timeout=5):
            held.set()
            release.wait(10)

    worker = threading.Thread(target=hold)
    worker.start()
    try:
        held.wait(5)
        result = library.suggest(store, current, query, deadline_s=2.0)
        assert result.suggestions == ()
    finally:
        release.set()
        worker.join()


def test_signature_file_is_private_json(tmp_path):
    related, *_ = _corpus(tmp_path)
    signature_for(store_for(tmp_path), related)
    path = related / signature.FILENAME
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert json.loads(path.read_text())["schema"] == signature.SCHEMA == 2


def test_post_stop_hook_writes_signature_after_release(tmp_path):
    from types import SimpleNamespace

    from tests.test_live_speaker_publication import _MarkerSession, _Owner

    related, *_ = _corpus(tmp_path)
    (related / ".active").write_text("{}")
    owner = _Owner(_MarkerSession(related))
    owner._runtime = SimpleNamespace(document_store=store_for(tmp_path))
    owner.complete_postprocessing()
    assert not (related / ".active").exists()
    cached = signature.read_cached(related)
    assert cached is not None and cached.title == "Launch budget review"


def test_mid_migration_candidate_does_not_abort_the_scan(tmp_path):
    related, unrelated, _, current = _corpus(tmp_path)
    store = store_for(tmp_path)
    profile = _live_profile(store, current)
    (unrelated / ".scarecrow.moving").mkdir()

    assert signature.read_cached(unrelated) is None
    assert signature_for(store, unrelated) is None
    result = library.suggest(store, current, profile)
    assert [s.key for s in result.suggestions] == [recording_key(related)]
