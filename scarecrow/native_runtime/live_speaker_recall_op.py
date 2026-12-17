"""Read-only ``recall_organization`` live speaker op.

The Mac asks for the organization the owner gave a recognized person in an
earlier recording before it adds that person to Participants. The op never
touches the speaker journal and never holds the runtime lock while scanning.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import RuntimeErrorCode

log = logging.getLogger(__name__)

RECALL_ORGANIZATION_OP = "recall_organization"
RECALL_ORGANIZATION_KEYS = frozenset({"op", "name"})
MAX_RECALL_NAME_CHARS = 80


def validate_recall_organization(payload: Mapping[str, object]) -> str:
    """Return the requested name of a ``recall_organization`` payload.

    Raises:
        RuntimeCommandError: The payload has keys other than ``op`` and
            ``name``, or the name is not a string of 1 to 80 characters.
    """
    if set(payload) != RECALL_ORGANIZATION_KEYS:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "recall_organization takes exactly op and name",
        )
    name = payload.get("name")
    if not isinstance(name, str) or not name or len(name) > MAX_RECALL_NAME_CHARS:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            f"name must be a string of 1 to {MAX_RECALL_NAME_CHARS} characters",
        )
    return name


def recall_organization_reply(
    coordinator, session_path: Path, payload: Mapping[str, object]
) -> dict[str, object]:
    """Validate and answer one ``recall_organization`` op without journaling."""
    from scarecrow.organization_recall import recall_organization

    name = validate_recall_organization(payload)
    store = getattr(coordinator, "document_store", None)
    if store is None:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "Organization recall is unavailable: no recordings library.",
        )
    return recall_organization(store, session_path, name)
