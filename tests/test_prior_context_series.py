"""Durable explicit series and ordinary-link prompt integration."""

from __future__ import annotations

import json
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.live_summary_prior import live_prior_block
from scarecrow.prior_context import (
    library,
    series,
    series_materialization,
)
from scarecrow.prior_context import (
    signature as signature_module,
)
from scarecrow.prior_context.admission import admission_block
from scarecrow.prior_context.block import FENCE_OPEN
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.series_registry import (
    MAX_BYTES,
    MAX_MEMBERS,
    Member,
    Registry,
    Series,
    SeriesStoreError,
    create_series,
    read_registry,
    registry_lock,
    set_enabled,
    write_registry,
)
from scarecrow.prior_context.signature import signature_for
from scarecrow.prior_context.store import DENIED, Link, read_links, record_decision
from scarecrow.session import Session
from tests._prior_context_support import make_recording, store_for


def _member(path: Path) -> Member:
    event = json.loads((path / "transcript.jsonl").read_text().splitlines()[0])
    return Member(recording_key(path), path.name, event["timestamp"])


def _registry(root: Path, members: tuple[Member, ...], revision: int = 1) -> Registry:
    series_id = "a" * 32
    item = Series(series_id, "Quarterly review", True, members)
    return write_registry(root, Registry("ok", revision, series_id, (item,)))


def _settings(registry: Registry, staged: tuple[series.StagedMember, ...]) -> dict:
    return {
        "series_id": registry.default_series_id,
        "registry_revision": registry.revision,
        "start_token": "f" * 32,
        "members": [item.to_dict() for item in staged],
    }


def test_start_settings_accept_three_maximum_unicode_members():
    settings = {
        "series_id": "a" * 32,
        "registry_revision": 9,
        "start_token": "f" * 32,
        "members": [
            {
                "recording_key": f"rk:{index:064x}",
                "address_hint": "🦉" * 255,
                "date_hint": "🗓" * 40,
                "title": "🧭" * 200,
                "verified": True,
            }
            for index in range(1, 4)
        ],
    }
    encoded_size = len(
        json.dumps(settings, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    )

    assert encoded_size > 4096
    assert encoded_size <= series.MAX_START_SETTINGS_BYTES
    assert series.validate_start_settings(settings) == settings


class _SessionOwner:
    _session_factory = Session

    def _default_cfg(self):
        from scarecrow.config import config

        return config


def _hold_registry_lock(root: str, locked, release) -> None:
    with registry_lock(Path(root)):
        locked.set()
        release.wait(5)


def test_registry_unknown_and_corrupt_files_are_visible_and_never_overwritten(tmp_path):
    path = tmp_path / "recording_series.json"
    path.write_text('{"schema":2,"revision":9,"series":[]}')
    before = path.read_bytes()
    assert read_registry(tmp_path).status == "unknown_schema"
    with pytest.raises(SeriesStoreError, match="unknown_schema"):
        create_series(tmp_path, "New", 0)
    assert path.read_bytes() == before

    path.write_text("{broken")
    before = path.read_bytes()
    assert read_registry(tmp_path).status == "corrupt"
    with pytest.raises(SeriesStoreError, match="corrupt"):
        create_series(tmp_path, "New", 0)
    assert path.read_bytes() == before

    path.write_bytes(b"x" * (MAX_BYTES + 1))
    assert read_registry(tmp_path).status == "corrupt"


def test_registry_revision_is_compare_and_swap(tmp_path):
    created = create_series(tmp_path, "Quarterly review", 0)
    assert created.revision == 1
    with pytest.raises(SeriesStoreError, match="revision_conflict"):
        create_series(tmp_path, "Stale writer", 0)
    assert read_registry(tmp_path).revision == 1


def test_registry_lock_serializes_a_writer_across_processes(tmp_path):
    context = multiprocessing.get_context("spawn")
    locked, release = context.Event(), context.Event()
    process = context.Process(
        target=_hold_registry_lock, args=(str(tmp_path), locked, release)
    )
    process.start()
    try:
        assert locked.wait(5)
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(create_series, tmp_path, "Quarterly review", 0)
            with pytest.raises(FutureTimeoutError):
                pending.result(timeout=0.1)
            release.set()
            created = pending.result(timeout=5)
        assert created.revision == 1
    finally:
        release.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(2)
    assert process.exitcode == 0


def test_series_staging_bypasses_heuristic_caps_but_keeps_eligibility(tmp_path):
    store = store_for(tmp_path)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    paths = []
    for index in range(205):
        name = (start + timedelta(minutes=index)).strftime("%Y-%m-%d_%H-%M-%S")
        path = make_recording(
            tmp_path,
            f"{name}_series-{index:03}",
            title=f"Series review {index}",
            summary="The planning decision remains open.",
            points=(f"Review item {index}",),
        )
        paths.append(path)
    (paths[-1] / ".active").write_text("active")
    incomplete = make_recording(
        tmp_path,
        "2025-01-10_12-00-00_incomplete",
        title="Incomplete review",
        finished=False,
    )
    registry = _registry(
        tmp_path, tuple(_member(path) for path in (*paths, incomplete))
    )

    result = series.stage(
        tmp_path,
        registry.default_series_id,
        registry.revision,
        store=store,
        now=datetime(2026, 10, 30, tzinfo=UTC),
    )

    assert result.complete
    assert result.pending == 0
    assert result.ineligible == 2
    assert len(result.members) == 3
    assert all(member.verified for member in result.members)
    assert [member.member.key for member in result.members] == [
        _member(path).key for path in paths[-4:-1][::-1]
    ]


def test_series_stage_resolves_newest_first_and_stops_at_requested_limit(
    tmp_path, monkeypatch
):
    store = store_for(tmp_path)
    start = datetime(2025, 1, 1, tzinfo=UTC)
    paths = [
        make_recording(
            tmp_path,
            (start + timedelta(minutes=index)).strftime("%Y-%m-%d_%H-%M-%S")
            + f"_series-{index:02}",
            title=f"Series call {index}",
            summary="A verified prior call.",
            points=(f"Decision {index}",),
        )
        for index in range(6)
    ]
    registry = _registry(tmp_path, tuple(_member(path) for path in paths))
    visited = []
    resolve = series._MemberPathResolver.resolve

    def track_resolve(resolver, member):
        visited.append(member.key)
        return resolve(resolver, member)

    monkeypatch.setattr(series._MemberPathResolver, "resolve", track_resolve)
    result = series.stage(
        tmp_path,
        registry.default_series_id,
        registry.revision,
        store=store,
        now=datetime(2026, 10, 30, tzinfo=UTC),
    )

    expected = [_member(path).key for path in paths[-1:-4:-1]]
    assert result.complete
    assert [member.member.key for member in result.members] == expected
    assert visited == expected


def test_member_hint_resolution_checks_deadline_before_each_identity_read(tmp_path):
    first = make_recording(tmp_path, "2025-01-10_09-00-00_first")
    second = make_recording(tmp_path, "2025-01-10_10-00-00_second")
    members = (_member(first), _member(second))
    ticks = iter((0.0, 1.0))

    paths, complete = series._resolve_member_paths(
        tmp_path, members, deadline=1.0, clock=lambda: next(ticks)
    )

    assert paths == {members[0].key: first}
    assert complete is False


def test_series_stage_stops_eligibility_checks_at_deadline(tmp_path, monkeypatch):
    store = store_for(tmp_path)
    newer = make_recording(tmp_path, "2025-01-10_10-00-00_newer")
    older = make_recording(tmp_path, "2025-01-10_09-00-00_older")
    members = (_member(newer), _member(older))
    registry = _registry(tmp_path, members)
    monotonic = [0.0]
    signature_calls = [0]
    real_signature = signature_module.signature_for

    def delayed_signature(*args, **kwargs):
        result = real_signature(*args, **kwargs)
        signature_calls[0] += 1
        if signature_calls[0] == 2:
            monotonic[0] = 1.1
        return result

    monkeypatch.setattr(signature_module, "signature_for", delayed_signature)

    result = series.stage(
        tmp_path,
        registry.default_series_id,
        registry.revision,
        store=store,
        deadline_s=1.0,
        clock=lambda: monotonic[0],
        now=datetime(2026, 10, 30, tzinfo=UTC),
    )

    assert result.complete is False
    assert result.pending == 1
    assert len(result.members) == 2
    assert result.members[0].verified is True
    assert result.members[1].member.key == members[1].key
    assert result.members[1].verified is False


def test_series_stage_clamps_long_titles_and_skips_unprintable_renames(
    tmp_path, monkeypatch
):
    store = store_for(tmp_path)
    long_title_path = make_recording(
        tmp_path,
        "2025-01-10_10-00-00_long-title",
        title="Long title",
        summary="The title is bounded before Start.",
        points=("Keep this prior decision",),
    )
    registry = _registry(tmp_path, (_member(long_title_path),))
    real_signature = signature_module.signature_for

    def long_signature(*args, **kwargs):
        signature = real_signature(*args, **kwargs)
        return SimpleNamespace(
            recording_key=signature.recording_key,
            title="T" * (series.MAX_STAGE_TITLE_CHARS + 25),
        )

    monkeypatch.setattr(signature_module, "signature_for", long_signature)
    result = series.stage(
        tmp_path,
        registry.default_series_id,
        registry.revision,
        store=store,
        now=datetime(2026, 10, 30, tzinfo=UTC),
    )
    assert result.complete
    assert len(result.members[0].title) == series.MAX_STAGE_TITLE_CHARS

    renamed = tmp_path / (long_title_path.name + "\u200b")
    long_title_path.rename(renamed)
    result = series.stage(
        tmp_path,
        registry.default_series_id,
        registry.revision,
        store=store,
        now=datetime(2026, 10, 30, tzinfo=UTC),
    )
    assert result.complete
    assert result.members == ()
    assert result.ineligible == 1


def test_manual_browse_finds_old_recordings_without_scoring_them(tmp_path):
    current = make_recording(tmp_path, "2026-10-20_10-00-00_current")
    old = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_old-review",
        title="Old review",
        summary="A distinct archived topic.",
    )

    result = library.browse(store_for(tmp_path), current)

    assert result.complete
    assert [item.key for item in result.suggestions] == [recording_key(old)]
    assert result.suggestions[0].match.score == 0
    assert result.diagnostics["reason"] == "eligible_candidates"


def test_frozen_start_materializes_only_chosen_series_into_real_prompts(tmp_path):
    store = store_for(tmp_path)
    previous = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_quarterly-review",
        title="Quarterly review",
        summary="The launch remains on hold pending the vendor quote.",
        points=("Confirm the launch date",),
        tasks=(("(Ana) Get the vendor quote", False),),
    )
    unrelated = make_recording(
        tmp_path,
        "2025-01-09_09-00-00_quarterly-review-copy",
        title="Quarterly review",
        summary="Unrelated meeting with the same title.",
        points=("Do not carry this decision",),
    )
    assert signature_for(store, previous) is not None
    registry = _registry(tmp_path, (_member(previous),))
    staged = series.stage(
        tmp_path, registry.default_series_id, registry.revision, store=store
    )
    assert staged.complete and len(staged.members) == 1
    settings = _settings(registry, staged.members)
    session = MonitoringMixin._make_session(
        _SessionOwner(),
        {
            "recordings_dir": tmp_path,
            "session_name": "2026-10-30_12-00-00_follow-up",
            "prior_context_series": settings,
        },
    )
    try:
        start = json.loads(
            (session.session_dir / "transcript.jsonl").read_text().splitlines()[0]
        )
        assert start["prior_context_series"] == settings
        links = read_links(session.session_dir)
        assert [item.target_key for item in links.confirmed()] == [
            recording_key(previous)
        ]
        raw_links = json.loads((session.session_dir / "prior_context.json").read_text())
        assert set(raw_links) == {"schema", "recording_key", "links"}
        assert recording_key(unrelated) not in links.decided_keys()

        live = live_prior_block(session.session_dir)
        assert FENCE_OPEN in live
        assert "Confirm the launch date" in live
        assert "Do not carry this decision" not in live

        session.finalize()
        job = SimpleNamespace(generation=SimpleNamespace(chars_per_token=4))
        poststop = admission_block(
            store, session.session_dir, job, 8192, max_chars=1000
        )
        assert FENCE_OPEN in poststop.text
        assert "Confirm the launch date" in poststop.text
        assert recording_key(previous) in poststop.block.used_keys
    finally:
        session.finalize()


@pytest.mark.parametrize("failure_site", ["add_current", "materialize_verified"])
def test_failed_frozen_start_closes_session_but_retains_evidence(
    tmp_path, monkeypatch, failure_site
):
    previous = make_recording(
        tmp_path,
        "2025-01-08_09-00-00_previous",
        title="Previous call",
        summary="A prior call.",
        points=("One decision",),
    )
    registry = _registry(tmp_path, (_member(previous),))
    settings = _settings(registry, ())
    owner = _SessionOwner()
    sessions = []

    def make_session(**kwargs):
        session = Session(**kwargs)
        sessions.append(session)
        return session

    owner._session_factory = make_session
    if failure_site == "add_current":
        expected_failure = "injected add_current failure"

        def fail_add_current(_transaction, _session_dir):
            raise OSError(expected_failure)

        monkeypatch.setattr(series.StartTransaction, "add_current", fail_add_current)
    else:
        expected_failure = "injected materialization failure"

        def fail_materialize(_session_dir, _members):
            raise OSError(expected_failure)

        monkeypatch.setattr(
            series_materialization, "materialize_verified", fail_materialize
        )

    with pytest.raises(OSError, match=expected_failure):
        MonitoringMixin._make_session(
            owner,
            {
                "recordings_dir": tmp_path,
                "session_name": "2026-10-30_12-00-00_failed-start",
                "prior_context_series": settings,
            },
        )

    assert len(sessions) == 1
    session = sessions[0]
    assert session._finalized is True
    assert session._transcript_file is None
    assert not session.active_marker_path.exists()
    transcript = session.session_dir / "transcript.jsonl"
    assert transcript.is_file()
    start = json.loads(transcript.read_text().splitlines()[0])
    assert start["type"] == "session_start"
    assert start["prior_context_series"] == settings
    fresh = read_registry(tmp_path)
    assert fresh.revision == registry.revision
    assert all(
        member.address != session.session_dir.name
        for item in fresh.series
        for member in item.members
    )


def test_full_series_capacity_is_rejected_before_session_creation(tmp_path):
    series_id = "a" * 32
    members = tuple(
        Member(f"rk:{index:064x}", f"recording-{index:04d}", "2025-01-01T00:00:00Z")
        for index in range(MAX_MEMBERS)
    )
    registry = write_registry(
        tmp_path,
        Registry("ok", 1, series_id, (Series(series_id, "Full", True, members),)),
    )
    calls = []
    owner = _SessionOwner()
    owner._session_factory = lambda **kwargs: calls.append(kwargs)

    with pytest.raises(SeriesStoreError, match="capacity"):
        MonitoringMixin._make_session(
            owner,
            {
                "recordings_dir": tmp_path,
                "session_name": "2026-10-30_12-00-00_over-capacity",
                "prior_context_series": _settings(registry, ()),
            },
        )

    assert calls == []
    assert not (tmp_path / "2026-10-30_12-00-00_over-capacity").exists()


def test_late_resolution_survives_disable_but_denial_wins(tmp_path):
    store = store_for(tmp_path)
    previous = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_rename-source",
        title="Rename source",
        summary="Keep this frozen decision available.",
        points=("Keep this frozen decision available.",),
    )
    previous_key = recording_key(previous)
    registry = _registry(tmp_path, (_member(previous),))
    frozen_member = series.StagedMember(_member(previous), "Rename source", False)
    settings = _settings(registry, (frozen_member,))
    session = MonitoringMixin._make_session(
        _SessionOwner(),
        {
            "recordings_dir": tmp_path,
            "session_name": "2026-10-30_12-05-00_follow-up",
            "prior_context_series": settings,
        },
    )
    try:
        # Turning off future reuse cannot alter this already frozen Start.
        set_enabled(
            tmp_path,
            registry.default_series_id,
            False,
            read_registry(tmp_path).revision,
        )
        renamed = previous.with_name("2025-01-10_09-00-00_renamed-source")
        previous.rename(renamed)
        resolved = series_materialization.resolve_frozen_members(
            store, session.session_dir, settings
        )
        assert resolved["linked"] == 1
        assert read_links(session.session_dir).get(previous_key).address == renamed.name
        assert "Keep this frozen decision available." in live_prior_block(
            session.session_dir
        )
        poststop = admission_block(
            store,
            session.session_dir,
            SimpleNamespace(generation=SimpleNamespace(chars_per_token=4)),
            8192,
            max_chars=1000,
        )
        assert "Keep this frozen decision available." in poststop.text

        # A later user decision remains authoritative even if another late
        # resolution request still carries the frozen member hint.
        record_decision(session.session_dir, Link(previous_key, DENIED))
        resolved = series_materialization.resolve_frozen_members(
            store, session.session_dir, settings
        )
        assert resolved["linked"] == 0
        assert read_links(session.session_dir).get(previous_key).state == DENIED
        assert "Keep this frozen decision available." not in live_prior_block(
            session.session_dir
        )
    finally:
        session.finalize()


def test_denial_arriving_during_rename_resolution_is_not_overwritten(
    tmp_path, monkeypatch
):
    store = store_for(tmp_path)
    previous = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_rename-race",
        title="Rename race",
        summary="Keep the explicit decision.",
    )
    previous_key = recording_key(previous)
    registry = _registry(tmp_path, (_member(previous),))
    frozen = _settings(
        registry, (series.StagedMember(_member(previous), "Rename race", False),)
    )
    session = MonitoringMixin._make_session(
        _SessionOwner(),
        {
            "recordings_dir": tmp_path,
            "session_name": "2026-10-30_12-06-00_race-follow-up",
            "prior_context_series": frozen,
        },
    )
    original_signature_for = signature_module.signature_for

    def deny_during_signature_check(*args, **kwargs):
        record_decision(session.session_dir, Link(previous_key, DENIED))
        return original_signature_for(*args, **kwargs)

    monkeypatch.setattr(signature_module, "signature_for", deny_during_signature_check)
    try:
        result = series_materialization.resolve_frozen_members(
            store, session.session_dir, frozen
        )
        assert result["linked"] == 0
        assert read_links(session.session_dir).get(previous_key).state == DENIED
    finally:
        session.finalize()


def test_denial_arriving_during_start_materialization_is_not_overwritten(
    tmp_path, monkeypatch
):
    previous = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_start-race",
        title="Start race",
        summary="Keep the explicit decision.",
    )
    previous_key = recording_key(previous)
    registry = _registry(tmp_path, (_member(previous),))
    staged = series.StagedMember(_member(previous), "Start race", True)
    settings = _settings(registry, (staged,))
    original_is_earlier = library.is_earlier

    def deny_before_materialization(candidate, current):
        result = original_is_earlier(candidate, current)
        if current.name.endswith("_start-race-follow-up"):
            record_decision(current, Link(previous_key, DENIED))
        return result

    monkeypatch.setattr(library, "is_earlier", deny_before_materialization)
    session = MonitoringMixin._make_session(
        _SessionOwner(),
        {
            "recordings_dir": tmp_path,
            "session_name": "2026-10-30_12-07-00_start-race-follow-up",
            "prior_context_series": settings,
        },
    )
    try:
        assert read_links(session.session_dir).get(previous_key).state == DENIED
    finally:
        session.finalize()


def test_registry_member_key_survives_rename_and_rejects_wrong_address(tmp_path):
    previous = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_before",
        title="Stable identity",
        summary="A completed recording.",
    )
    expected_key = recording_key(previous)
    stale_hint = _member(previous)
    renamed = previous.with_name("2025-01-10_09-00-00_after")
    previous.rename(renamed)
    assert recording_key(renamed) == expected_key

    registry = _registry(tmp_path, (stale_hint,))
    staged = series.stage(
        tmp_path,
        registry.default_series_id,
        registry.revision,
        store=store_for(tmp_path),
    )
    assert staged.members[0].member.key == expected_key
    assert staged.members[0].member.address == renamed.name
