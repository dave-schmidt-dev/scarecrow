"""Local, owner-curated recording references (E1 core)."""

from .catalog import CatalogLoadResult, CatalogStore
from .matching import match_entries, project_reference, stable_reference_id
from .models import (
    CatalogEntry,
    CatalogSnapshot,
    EnrichmentDocument,
    EnrichmentItem,
    MatchBatch,
    ReferenceProjection,
    SourceEntry,
)
from .settings import (
    EnrichmentMode,
    EnrichmentSettings,
    FrozenEnrichmentSettings,
    freeze_settings,
)
from .store import EnrichmentStore, LoadResult

__all__ = [
    "CatalogEntry",
    "CatalogLoadResult",
    "CatalogSnapshot",
    "CatalogStore",
    "EnrichmentDocument",
    "EnrichmentItem",
    "EnrichmentMode",
    "EnrichmentSettings",
    "EnrichmentStore",
    "FrozenEnrichmentSettings",
    "LoadResult",
    "MatchBatch",
    "ReferenceProjection",
    "SourceEntry",
    "freeze_settings",
    "match_entries",
    "project_reference",
    "stable_reference_id",
]
