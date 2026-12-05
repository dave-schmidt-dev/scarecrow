"""Injected TMPDIR roots and synthetic selection persistence only."""

from dataclasses import FrozenInstanceError

import pytest

from scarecrow.components.assets import LoadReceipt, inspect_asset
from scarecrow.components.settings_store import SettingsStore
from tests.test_component_assets import gguf_bytes


@pytest.fixture
def selection(tmp_path):
    path = tmp_path / "fixture.gguf"
    path.write_bytes(gguf_bytes())
    return inspect_asset(path)


def store(tmp_path):
    return SettingsStore(project_root=tmp_path, state_root=tmp_path / ".state")


def test_idempotent_revision_guard_and_relaunch(tmp_path, selection):
    first = store(tmp_path)
    saved = first.save(selection, expected_revision=0)
    assert saved.revision == 1
    assert not saved.load_verified
    assert first.save(selection, expected_revision=1) == saved
    assert store(tmp_path).snapshot() == saved
    before = first.path.read_bytes()
    with pytest.raises(ValueError, match="Stale"):
        store(tmp_path).save(selection, expected_revision=0)
    assert first.path.read_bytes() == before


def test_sharded_asset_selection_survives_relaunch_and_invalidates_any_part(tmp_path):
    paths = []
    for number in range(3):
        path = tmp_path / f"model-{number + 1:05d}-of-00003.gguf"
        path.write_bytes(
            gguf_bytes(
                architecture="qwen4",
                extra={
                    "split.no": number,
                    "split.count": 3,
                    "split.tensors.count": 3,
                },
            )
        )
        paths.append(path)
    settings = store(tmp_path)
    saved = settings.save(inspect_asset(paths[0]), expected_revision=0)
    restored = store(tmp_path).snapshot()
    assert restored == saved
    assert restored.asset.shards == tuple(map(str, paths[1:]))

    paths[2].write_bytes(paths[2].read_bytes()[:-1] + b"x")
    invalid = store(tmp_path).snapshot()
    assert invalid.invalidated and invalid.receipt is None


def test_changed_asset_invalidation_persists(tmp_path, selection):
    receipt = LoadReceipt("synthetic-owner", selection.sha256, "fixture", True)
    saved = store(tmp_path).save(selection, expected_revision=0, receipt=receipt)
    assert saved.load_verified and saved.receipt.synthetic
    (tmp_path / "fixture.gguf").write_bytes(gguf_bytes(payload=b"1234"))
    invalid = store(tmp_path).snapshot()
    assert invalid.invalidated and not invalid.load_verified
    assert invalid.revision == 2
    assert store(tmp_path).snapshot() == invalid
    # Restoring bytes must not resurrect an old load receipt.
    (tmp_path / "fixture.gguf").write_bytes(gguf_bytes())
    assert store(tmp_path).snapshot() == invalid


def test_admitted_job_is_immutable_across_selection(tmp_path, selection):
    settings = store(tmp_path)
    settings.save(selection, expected_revision=0)
    job = settings.admit()
    second = tmp_path / "second.gguf"
    second.write_bytes(gguf_bytes(payload=b"1234"))
    settings.save(inspect_asset(second), expected_revision=1)
    assert job.asset == selection and job.revision == 1
    assert settings.admit().asset.path == str(second)
    with pytest.raises(FrozenInstanceError):
        job.revision = 10


def test_corrupt_store_is_preserved(tmp_path, selection):
    settings = store(tmp_path)
    settings.root.mkdir()
    settings.path.write_bytes(b"invalid")
    with pytest.raises(ValueError):
        settings.save(selection, expected_revision=0)
    assert settings.path.read_bytes() == b"invalid"


def test_missing_asset_cannot_be_admitted(tmp_path, selection):
    settings = store(tmp_path)
    settings.save(selection, expected_revision=0)
    (tmp_path / "fixture.gguf").unlink()
    with pytest.raises(ValueError, match="unchanged"):
        settings.admit()
    assert store(tmp_path).snapshot().invalidated


def test_state_root_must_be_project_contained(tmp_path):
    with pytest.raises(ValueError, match="contained"):
        SettingsStore(project_root=tmp_path / "project", state_root=tmp_path)


def test_symlink_store_cannot_redirect_write(tmp_path, selection):
    settings = store(tmp_path)
    settings.root.mkdir()
    target = tmp_path / "untouched"
    target.write_text("original")
    settings.path.symlink_to(target)
    with pytest.raises(OSError):
        settings.save(selection, expected_revision=0)
    assert target.read_text() == "original"


def test_idempotent_reference_save_preserves_owner_receipt(tmp_path, selection):
    settings = store(tmp_path)
    receipt = LoadReceipt("synthetic-owner", selection.sha256, "fixture", True)
    verified = settings.save(selection, expected_revision=0, receipt=receipt)
    before = settings.path.read_bytes()
    assert settings.save(selection, expected_revision=1) == verified
    assert settings.path.read_bytes() == before
    assert store(tmp_path).snapshot().receipt.synthetic


def test_clear_is_atomic_cas_idempotent_and_preserves_admitted_job(tmp_path, selection):
    settings = store(tmp_path)
    saved = settings.save(selection, expected_revision=0)
    job = settings.admit()
    before = settings.path.read_bytes()
    with pytest.raises(ValueError, match="Stale"):
        settings.clear(expected_revision=0)
    assert settings.path.read_bytes() == before
    cleared = settings.clear(expected_revision=1)
    assert cleared.revision == 2 and cleared.asset is None
    assert cleared.receipt is None and not cleared.invalidated
    assert store(tmp_path).snapshot() == cleared
    assert settings.clear(expected_revision=2) == cleared
    assert job == saved and job.asset == selection
    with pytest.raises(ValueError, match="unchanged"):
        settings.admit()
    with pytest.raises(ValueError, match="Stale"):
        settings.clear(expected_revision=1)


@pytest.mark.parametrize("revision", [-1, True, 2**53, "1", None])
def test_clear_rejects_invalid_revision_without_writing(tmp_path, revision):
    settings = store(tmp_path)
    with pytest.raises(ValueError, match="revision"):
        settings.clear(expected_revision=revision)
    assert not settings.root.exists()
