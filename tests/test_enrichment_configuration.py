"""Backend-owned defaults/catalog lifecycle, receipts and capture freezing."""

from scarecrow.enrichment.configuration import EnrichmentConfiguration
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests._native_runtime_support import command
from tests.test_enrichment_runtime import ManualExecutor, SyntheticCapture


def call(runtime, action, **fields):
    return runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ENRICHMENT,
            "config-transport",
            {
                "action": action,
                "library_id": str(runtime.document_store.recordings_root),
                **fields,
            },
        )
    )


def entry(name="Acme"):
    return {
        "entry_id": "company",
        "display_name": name,
        "aliases": [name],
        "metadata": {"Owner note": "  exact owner value  "},
        "url": "https://example.test/acme",
    }


def owner(tmp_path):
    root = tmp_path / "recordings"
    root.mkdir()
    return RuntimeCoordinator(
        capture=SyntheticCapture(root),
        recordings_root=root,
        enrichment_executor=ManualExecutor(),
    )


def test_absent_settings_reads_create_no_files_or_locks(tmp_path):
    root = tmp_path / "absent"
    config = EnrichmentConfiguration(root)
    state = config.summary()
    assert state["mode"] == "off" and state["settings_revision"] == 0
    assert state["catalog_status"] == "absent"
    assert not root.exists()


def test_enable_empty_catalog_is_persisted_and_restart_loaded(tmp_path):
    runtime = owner(tmp_path)
    saved = call(
        runtime,
        "settings_update",
        mode="local_catalog",
        expected_settings_revision=0,
        command_id="enable",
    )
    assert saved.ok, saved.error
    assert saved.payload["catalog_count"] == 0
    assert saved.payload["mode"] == "local_catalog"
    assert saved.payload["receipt"]["command_id"] == "enable"
    root = runtime.document_store.recordings_root
    restarted = RuntimeCoordinator(
        recordings_root=root, enrichment_executor=ManualExecutor()
    )
    assert restarted.enrichment.settings.mode == "local_catalog"
    assert restarted.enrichment.catalog.entries == ()
    assert call(
        runtime,
        "settings_update",
        mode="local_catalog",
        expected_settings_revision=0,
        command_id="enable",
    ).ok
    assert not call(
        runtime,
        "settings_update",
        mode="off",
        expected_settings_revision=0,
        command_id="enable",
    ).ok
    restarted.shutdown()
    runtime.shutdown()


def test_catalog_exact_values_revision_retry_and_removal(tmp_path):
    runtime = owner(tmp_path)
    added = call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=0,
        command_id="add",
        entry=entry(),
    )
    assert added.ok, added.error
    replay = call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=0,
        command_id="add",
        entry=entry(),
    )
    assert replay.payload["receipt"] == added.payload["receipt"]
    assert not call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=0,
        command_id="other",
        entry=entry("Other"),
    ).ok
    page = call(runtime, "catalog_read").payload
    assert page["entries"] == [entry()]
    removed = call(
        runtime,
        "catalog_remove",
        expected_catalog_revision=1,
        command_id="remove",
        entry_id="company",
    )
    assert removed.ok and removed.payload["catalog_count"] == 0
    assert runtime.enrichment.catalog.revision == 2
    assert not call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=2,
        command_id="add",
        entry=entry("Changed"),
    ).ok
    runtime.shutdown()


def test_active_capture_keeps_frozen_catalog_and_future_start_uses_update(tmp_path):
    runtime = owner(tmp_path)
    assert call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=0,
        command_id="add",
        entry=entry(),
    ).ok
    assert call(
        runtime,
        "settings_update",
        expected_settings_revision=0,
        command_id="on",
        mode="local_catalog",
    ).ok
    assert runtime.dispatch(command("start", session="first")).ok
    job = runtime.enrichment.job
    assert call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=1,
        command_id="rename",
        entry=entry("Changed"),
    ).ok
    assert job.catalog.entries[0].display_name == "Acme"
    assert (
        runtime.document_store.enrichment_export_catalog().entries[0].display_name
        == "Changed"
    )
    assert runtime.dispatch(command("stop", "stop")).ok
    assert runtime.dispatch(command("start", "start2", session="second")).ok
    assert runtime.enrichment.job.catalog.entries[0].display_name == "Changed"
    runtime.shutdown()


def test_invalid_catalog_never_blocks_capture_or_is_overwritten(tmp_path):
    runtime = owner(tmp_path)
    root = runtime.document_store.recordings_root
    bad = root / "enrichment_catalog.json"
    bad.write_text('{"schema":99}')
    response = call(
        runtime,
        "settings_update",
        mode="local_catalog",
        expected_settings_revision=0,
        command_id="on",
    )
    assert not response.ok
    assert bad.read_text() == '{"schema":99}'
    assert runtime.dispatch(command("start", session="safe")).ok
    runtime.shutdown()


def test_library_fence_and_config_symlinks_refuse_mutation(tmp_path):
    runtime = owner(tmp_path)
    bad = runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_ENRICHMENT,
            "wrong",
            {
                "action": "settings_update",
                "library_id": "/other",
                "mode": "off",
                "expected_settings_revision": 0,
                "command_id": "x",
            },
        )
    )
    assert not bad.ok
    root = runtime.document_store.recordings_root
    target = tmp_path / "retained"
    target.write_text("retained")
    (root / "enrichment_settings.json").symlink_to(target)
    assert not call(
        runtime,
        "settings_update",
        expected_settings_revision=0,
        mode="off",
        command_id="x",
    ).ok
    assert target.read_text() == "retained"
    runtime.shutdown()


def test_persisted_enabled_but_invalid_catalog_keeps_start_available(tmp_path):
    runtime = owner(tmp_path)
    assert call(
        runtime,
        "settings_update",
        mode="local_catalog",
        expected_settings_revision=0,
        command_id="on",
    ).ok
    root = runtime.document_store.recordings_root
    (root / "enrichment_catalog.json").write_text('{"schema":99}')
    restarted = RuntimeCoordinator(
        capture=SyntheticCapture(root),
        recordings_root=root,
        enrichment_executor=ManualExecutor(),
    )
    state = call(restarted, "settings_read")
    assert state.ok and state.payload["catalog_status"] == "invalid"
    assert restarted.dispatch(command("start", session="invalid-catalog-start")).ok
    assert restarted.enrichment.job.status == "unavailable"
    restarted.shutdown()
    runtime.shutdown()


def test_changed_library_directory_refuses_settings_write(tmp_path):
    runtime = owner(tmp_path)
    root = runtime.document_store.recordings_root
    root.rename(root.with_name("original-library"))
    root.mkdir()
    response = call(
        runtime,
        "settings_update",
        mode="off",
        expected_settings_revision=0,
        command_id="wrong-root",
    )
    assert not response.ok
    assert not (root / "enrichment_settings.json").exists()
    runtime.shutdown()


def test_unicode_metadata_command_digest_uses_codepoint_sorted_pairs(tmp_path):
    from scarecrow.enrichment.configuration import request_digest

    runtime = owner(tmp_path)
    value = entry("Straße😀")
    value["entry_id"] = "unicode"
    value["metadata"] = {"😀": "face", "\uf8ff": "privateuse"}
    value["url"] = None
    saved = call(
        runtime,
        "catalog_upsert",
        expected_catalog_revision=0,
        command_id="unicode",
        entry=value,
    )
    assert saved.ok
    expected_entry = {**value, "metadata": [["\uf8ff", "privateuse"], ["😀", "face"]]}
    expected = request_digest(
        {
            "action": "catalog_upsert",
            "expected_revision": 0,
            "entry_id": None,
            "entry": expected_entry,
        }
    )
    assert saved.payload["receipt"]["request_digest"] == expected
    assert (
        call(runtime, "catalog_read").payload["entries"][0]["metadata"]
        == value["metadata"]
    )
    runtime.shutdown()
