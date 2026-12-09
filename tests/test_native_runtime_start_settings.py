"""Start settings reject stale series authority before creating a session."""

from __future__ import annotations

from pathlib import Path

import pytest

from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.prior_context.series_registry import SeriesStoreError, create_series


class _Owner:
    def __init__(self, factory):
        self._session_factory = factory

    def _default_cfg(self):
        from scarecrow.config import config

        return config


def _settings(series_id: str, revision: int) -> dict:
    return {
        "series_id": series_id,
        "registry_revision": revision,
        "start_token": "c" * 32,
        "members": [],
    }


def test_legacy_start_without_series_keeps_original_factory_payload(tmp_path):
    calls = []
    owner = _Owner(lambda **payload: calls.append(payload) or "legacy-session")

    result = MonitoringMixin._make_session(
        owner,
        {"recordings_dir": tmp_path, "session_name": "2026-10-30_12-00-00_legacy"},
    )

    assert result == "legacy-session"
    assert len(calls) == 1
    assert "prior_context_series" not in calls[0]


@pytest.mark.parametrize(
    "change",
    [
        {"extra": True},
        {"start_token": "not-a-token"},
        {"members": [{"recording_key": "rk:bad"}]},
    ],
)
def test_malformed_start_series_fails_before_config_or_factory(tmp_path, change):
    calls = []
    owner = _Owner(lambda **payload: calls.append(payload) or "unexpected")
    owner._default_cfg = lambda: (_ for _ in ()).throw(AssertionError("config read"))
    settings = _settings("a" * 32, 0)
    settings.update(change)

    with pytest.raises(SeriesStoreError, match="invalid_start_settings"):
        MonitoringMixin._make_session(
            owner,
            {"recordings_dir": tmp_path, "prior_context_series": settings},
        )

    assert calls == []


def test_stale_revision_fails_before_session_factory(tmp_path):
    calls = []
    owner = _Owner(lambda **payload: calls.append(payload) or "unexpected")
    current = create_series(tmp_path, "Quarterly review", 0)
    create_series(tmp_path, "Newer series", current.revision)

    with pytest.raises(SeriesStoreError, match="revision_conflict"):
        MonitoringMixin._make_session(
            owner,
            {
                "recordings_dir": Path(tmp_path),
                "prior_context_series": _settings(
                    current.default_series_id, current.revision
                ),
            },
        )

    assert calls == []


def test_pre_start_title_becomes_pending_rename_not_directory(tmp_path):
    """Regression: "CB Ricki Call" became the folder name and broke the recording ID."""
    from scarecrow.recording_identity import is_capture_dir_name, is_recording_id
    from scarecrow.session import Session
    from scarecrow.summarizer.requests import safe_id

    sessions = []

    def factory(**kwargs):
        sessions.append(Session(**kwargs))
        return sessions[-1]

    owner = _Owner(factory)
    session = MonitoringMixin._make_session(
        owner, {"recordings_dir": tmp_path, "session_name": "CB Ricki Call"}
    )
    try:
        assert is_capture_dir_name(session.session_dir.name)
        assert is_recording_id(session.session_dir.name)
        assert safe_id(session.session_dir.name) == session.session_dir.name
        assert len(session.session_dir.name) == 19
        assert owner._start_session_title == "CB Ricki Call"
        assert session.pending_rename_target() == (
            f"{session.session_dir.name}_cb-ricki-call"
        )
    finally:
        session.finalize()


def test_timestamp_led_session_name_is_kept_verbatim():
    from scarecrow.capture_executor.session_naming import split_start_name
    from scarecrow.recording_identity import is_capture_dir_name

    assert is_capture_dir_name("2026-10-30_12-00-00_legacy")
    assert split_start_name("2026-10-30_12-00-00_legacy") == (
        None,
        "2026-10-30_12-00-00_legacy",
    )
    assert not is_capture_dir_name("2026-10-30_12-00-00_Mixed")
    assert split_start_name("Standup") == ("Standup", None)
    assert split_start_name("a/b") == ("a/b", None)
    assert split_start_name("-lead") == ("-lead", None)
    assert split_start_name("  ") == (None, None)
    assert split_start_name(None) == (None, None)
