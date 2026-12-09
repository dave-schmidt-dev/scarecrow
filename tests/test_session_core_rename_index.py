"""Automatic-report index safety during session directory rename."""

from scarecrow.session.core import Session


def test_failed_alias_preparation_keeps_old_index_entry(tmp_path, monkeypatch):
    import scarecrow.automatic_report_index as report_index

    session = Session(
        base_dir=tmp_path,
        automatic_report=True,
        name="2026-01-01_00-00-00",
    )
    old = session.session_dir
    new = tmp_path / "2026-01-01_00-00-00_renamed"
    removed = []

    def fail_prepare(*_args):
        raise OSError("synthetic alias preparation failure")

    monkeypatch.setattr(
        report_index, "prepare_pending_automatic_report_rename", fail_prepare
    )
    monkeypatch.setattr(
        report_index,
        "remove_pending_automatic_report",
        lambda _root, address: removed.append(address),
    )

    session._move_session_dir(new)

    assert session.session_dir == new and new.is_dir()
    assert not old.exists()
    assert removed == []
