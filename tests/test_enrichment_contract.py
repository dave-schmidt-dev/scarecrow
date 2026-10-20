"""Focused schema, settings and catalog lifecycle contracts."""

from __future__ import annotations

from dataclasses import replace

import pytest

from scarecrow.enrichment.catalog import CATALOG_FILENAME, CatalogStore
from scarecrow.enrichment.models import CatalogEntry, CatalogSnapshot
from scarecrow.enrichment.settings import EnrichmentSettings, freeze_settings
from scarecrow.enrichment.validation import (
    MAX_ALIAS_CODEPOINTS,
    MAX_ALIASES_PER_RECORD,
    MAX_CATALOG_BYTES,
    MAX_CATALOG_RECORDS,
    MAX_DECISION_HISTORY,
    MAX_ENTRY_TEXT_BYTES,
    MAX_ITEMS,
    MAX_LINES_PER_TICK,
    MAX_METADATA_FIELDS,
    MAX_PROPOSALS_PER_TICK,
    MAX_SIDECAR_BYTES,
    MAX_TOTAL_ALIASES,
    MAX_URL_BYTES,
    EnrichmentError,
    validate_catalog_entry,
    validate_catalog_snapshot,
)


def _entry(entry_id: str = "company-1") -> CatalogEntry:
    return CatalogEntry(
        entry_id=entry_id,
        display_name="Acme Corporation",
        aliases=("Acme", "Acme Corporation"),
        metadata=(("kind", "organization"), ("note", "owner supplied")),
        url="https://example.test/acme",
    )


def test_settings_default_off_and_freeze_catalog_snapshot() -> None:
    snapshot = CatalogSnapshot("catalog-1", 1, (_entry(),))
    assert EnrichmentSettings().mode == "off"
    frozen = freeze_settings(EnrichmentSettings("local_catalog"), snapshot)
    assert frozen.mode == "local_catalog"
    assert frozen.catalog is snapshot
    assert freeze_settings(EnrichmentSettings(), snapshot).catalog is None
    with pytest.raises(ValueError, match="requires an immutable snapshot"):
        freeze_settings(EnrichmentSettings("local_catalog"), None)


def test_named_limits_are_finite_and_explicit() -> None:
    assert MAX_CATALOG_RECORDS == 500
    assert MAX_CATALOG_BYTES == 256 * 1024
    assert MAX_SIDECAR_BYTES == 2 * 1024 * 1024
    assert (MAX_ITEMS, MAX_DECISION_HISTORY, MAX_LINES_PER_TICK) == (1000, 1000, 100)
    assert MAX_ENTRY_TEXT_BYTES == 64 * 1024
    assert (MAX_ALIASES_PER_RECORD, MAX_ALIAS_CODEPOINTS) == (8, 128)
    assert MAX_TOTAL_ALIASES == MAX_PROPOSALS_PER_TICK == 1000
    assert MAX_METADATA_FIELDS == 32
    assert MAX_URL_BYTES == 4096


def test_catalog_rename_keeps_stable_id_and_delete_stops_future_catalogs(
    tmp_path,
) -> None:
    store = CatalogStore(tmp_path)
    first = store.initialize("catalog-1", (_entry(),))
    renamed_entry = replace(
        first.entries[0], display_name="Acme Holdings", aliases=("Acme Holdings",)
    )
    renamed = store.upsert(renamed_entry, expected_revision=first.revision)
    assert renamed.revision == 2
    assert renamed.entries[0].entry_id == first.entries[0].entry_id
    assert first.entries[0].display_name == "Acme Corporation"
    assert renamed.entries[0].display_name == "Acme Holdings"
    deleted = store.remove("company-1", expected_revision=renamed.revision)
    assert deleted.revision == 3
    assert deleted.entries == ()
    assert store.load().snapshot == deleted
    with pytest.raises(EnrichmentError, match="revision or entry changed"):
        store.remove("company-1", expected_revision=renamed.revision)


def test_catalog_rejects_non_https_urls_and_unknown_schema(tmp_path) -> None:
    with pytest.raises(EnrichmentError, match="HTTPS URL"):
        CatalogStore(tmp_path).initialize(
            "catalog-1", (replace(_entry(), url="http://example.test/acme"),)
        )
    catalog = tmp_path / CATALOG_FILENAME
    catalog.write_text('{"schema":2}', encoding="utf-8")
    result = CatalogStore(tmp_path).load()
    assert result.status == "invalid"
    assert "schema" in result.error


def test_catalog_record_alias_and_total_alias_caps_are_enforced() -> None:
    too_many_records = tuple(
        CatalogEntry(f"record-{index}", f"Record {index}", (f"Alias {index}",))
        for index in range(MAX_CATALOG_RECORDS + 1)
    )
    with pytest.raises(EnrichmentError, match="record count"):
        validate_catalog_snapshot(CatalogSnapshot("catalog-1", 1, too_many_records))
    with pytest.raises(EnrichmentError, match="one to eight aliases"):
        validate_catalog_entry(
            CatalogEntry(
                "record-1",
                "Record",
                tuple(f"Alias {index}" for index in range(MAX_ALIASES_PER_RECORD + 1)),
            )
        )
    with pytest.raises(EnrichmentError, match="codepoint limit"):
        validate_catalog_entry(
            CatalogEntry("record-1", "Record", ("a" * (MAX_ALIAS_CODEPOINTS + 1),))
        )
    too_many_aliases = tuple(
        CatalogEntry(
            f"record-{record}",
            f"Record {record}",
            tuple(f"Alias {record}-{index}" for index in range(MAX_ALIASES_PER_RECORD)),
        )
        for record in range(MAX_TOTAL_ALIASES // MAX_ALIASES_PER_RECORD + 1)
    )
    with pytest.raises(EnrichmentError, match="alias count"):
        validate_catalog_snapshot(CatalogSnapshot("catalog-1", 1, too_many_aliases))


def test_catalog_rejects_symlink_and_oversized_file(tmp_path) -> None:
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (tmp_path / CATALOG_FILENAME).symlink_to(target)
    result = CatalogStore(tmp_path).load()
    assert result.status == "invalid"
    assert "regular" in result.error or "invalid" in result.error

    (tmp_path / CATALOG_FILENAME).unlink()
    (tmp_path / CATALOG_FILENAME).write_bytes(b" " * (MAX_CATALOG_BYTES + 1))
    result = CatalogStore(tmp_path).load()
    assert result.status == "invalid"
    assert "limit" in result.error


def test_interrupted_catalog_publish_preserves_prior_valid_bytes(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.enrichment.catalog as catalog_module

    store = CatalogStore(tmp_path)
    first = store.initialize("catalog-1", (_entry(),))
    before = (tmp_path / CATALOG_FILENAME).read_bytes()

    def interrupt(*_args, **_kwargs):
        raise OSError("simulated interruption before atomic publish")

    monkeypatch.setattr(catalog_module, "atomic_publish", interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        store.upsert(replace(first.entries[0], aliases=("Acme Group",)), 1)
    assert (tmp_path / CATALOG_FILENAME).read_bytes() == before
    loaded = store.load()
    assert loaded.status == "valid"
    assert loaded.snapshot == first
