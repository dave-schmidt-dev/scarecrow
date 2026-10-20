"""Revisioned backend settings/catalog actions on the existing archive command."""

from __future__ import annotations

import json

from scarecrow.runtime_protocol import EventName, RuntimeErrorCode, RuntimeResponse

from .configuration import CONFIGURATION_ACTIONS
from .models import CatalogEntry
from .scheduler import MAX_PAGE_BYTES, MAX_PAGE_ITEMS
from .settings import EnrichmentSettings
from .validation import (
    EnrichmentCapacityError,
    EnrichmentConflictError,
    EnrichmentError,
    validate_identifier,
)


def dispatch(runtime, command):
    """Validate intents, publish durable receipts and refresh the Start cache."""
    try:
        p = dict(command.payload)
        action = p.get("action")
        allowed = {
            "action",
            "library_id",
            "command_id",
            "mode",
            "expected_settings_revision",
            "expected_catalog_revision",
            "catalog_digest",
            "cursor",
            "limit",
            "entry",
            "entry_id",
        }
        if (
            not isinstance(action, str)
            or action not in CONFIGURATION_ACTIONS
            or set(p) - allowed
        ):
            raise EnrichmentError("unknown enrichment configuration fields")
        service = runtime.enrichment
        manager = service.configuration
        if p.get("library_id") != str(manager.directory) and not (
            action == "settings_read" and "library_id" not in p
        ):
            raise EnrichmentConflictError("recording library changed")
        receipt = None
        if action in {"settings_update", "catalog_upsert", "catalog_remove"}:
            validate_identifier(p.get("command_id"), "command ID")
            key = (
                "expected_settings_revision"
                if action == "settings_update"
                else "expected_catalog_revision"
            )
            if type(p.get(key)) is not int or p[key] < 0:
                raise EnrichmentError("expected configuration revision is required")
            if action == "settings_update":
                EnrichmentSettings(p.get("mode"))
                receipt = manager.update_settings(p["mode"], p[key], p["command_id"])
            else:
                entry = _entry(p.get("entry")) if action == "catalog_upsert" else None
                receipt = manager.update_catalog(
                    action, p[key], p["command_id"], entry, p.get("entry_id")
                )
        state = manager.read()
        if receipt and (state[2] is not None or state[3] == "invalid"):
            raise EnrichmentConflictError(
                "configuration changed during publication; reload"
            )
        service.cache_configuration(EnrichmentSettings(state[0]["mode"]), state[1])
        result = manager.summary(state)
        result["receipt"] = receipt
        if action == "catalog_read":
            catalog = state[1]
            cursor, limit = p.get("cursor", 0), p.get("limit", MAX_PAGE_ITEMS)
            if (
                type(cursor) is not int
                or cursor < 0
                or cursor > 500
                or type(limit) is not int
                or not 1 <= limit <= MAX_PAGE_ITEMS
            ):
                raise EnrichmentError("invalid catalog page bound")
            if cursor and (
                p.get("expected_catalog_revision") != result["catalog_revision"]
                or p.get("catalog_digest") != result["catalog_digest"]
            ):
                raise EnrichmentConflictError("catalog page identity changed")
            entries = catalog.entries if catalog else ()
            if cursor > len(entries):
                raise EnrichmentError("catalog cursor exceeds count")
            rows = []
            for entry in entries[cursor : cursor + limit]:
                row = {
                    "entry_id": entry.entry_id,
                    "display_name": entry.display_name,
                    "aliases": list(entry.aliases),
                    "metadata": dict(entry.metadata),
                    "url": entry.url,
                }
                if (
                    len(
                        json.dumps(
                            {**result, "entries": [*rows, row]}, ensure_ascii=False
                        ).encode()
                    )
                    > MAX_PAGE_BYTES - 1024
                ):
                    if not rows:
                        raise EnrichmentCapacityError(
                            "catalog entry exceeds page budget"
                        )
                    break
                rows.append(row)
            result.update(
                entries=rows,
                next_cursor=cursor + len(rows)
                if cursor + len(rows) < len(entries)
                else None,
            )
        if receipt:
            runtime._emit(
                EventName.ENRICHMENT, kind="configuration", **manager.summary(state)
            )
        if len(json.dumps(result, ensure_ascii=False).encode()) > MAX_PAGE_BYTES:
            raise EnrichmentCapacityError("configuration response exceeds page budget")
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=result,
            command=command.name.value,
        )
    except EnrichmentCapacityError as exc:
        code, error = RuntimeErrorCode.DOCUMENT_CAPACITY, str(exc)
    except EnrichmentConflictError as exc:
        code, error = RuntimeErrorCode.STALE, str(exc)
    except (ValueError, TypeError, KeyError) as exc:
        code, error = RuntimeErrorCode.INVALID_COMMAND, str(exc)
    except OSError as exc:
        code, error = RuntimeErrorCode.UNAVAILABLE, str(exc)
    return RuntimeResponse(
        command.request_id,
        False,
        runtime.state,
        error_code=code,
        error=error,
        command=command.name.value,
    )


def _entry(value):
    if (
        not isinstance(value, dict)
        or value.keys() != {"entry_id", "display_name", "aliases", "metadata", "url"}
        or not isinstance(value["aliases"], list)
        or not isinstance(value["metadata"], dict)
    ):
        raise EnrichmentError("invalid catalog entry fields")
    return CatalogEntry(
        value["entry_id"],
        value["display_name"],
        tuple(value["aliases"]),
        value["metadata"],
        value["url"],
    )
