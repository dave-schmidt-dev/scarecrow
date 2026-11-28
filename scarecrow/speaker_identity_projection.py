"""Project stored speaker matches onto explicitly grouped local identities."""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import wraps
from pathlib import Path

from .speaker_identities import get_identity_store

_CATALOG_CACHE_LIMIT = 16
_catalog_cache_lock = threading.RLock()
_catalog_cache: OrderedDict[Path, tuple[tuple, dict]] = OrderedDict()


def _guard_catalog(method):
    """Keep cache lookup and refresh inside the lifecycle recovery gate."""

    @wraps(method)
    def wrapper(recordings_root, *args, **kwargs):
        if recordings_root is None:
            return method(recordings_root, *args, **kwargs)
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(recordings_root):
            return method(recordings_root, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class ProjectedMatch:
    """A candidate retaining its original source identity for safe follow-up."""

    name: str
    score: float
    tier: str
    person_id: str | None = None
    member_id: str | None = None
    source: str = "known_speakers"


@_guard_catalog
def load_identity_catalog(recordings_root: Path | str | None) -> dict:
    """Reuse a fresh catalog until a library or identity file changes."""
    if recordings_root is None:
        return {"revision": 0, "people": []}
    root = Path(recordings_root).resolve()
    fingerprint = tuple(
        _file_signature(root / filename)
        for filename in (
            "known_speakers.json",
            "voice_references.json",
            "speaker_identities.json",
        )
    )
    with _catalog_cache_lock:
        cached = _catalog_cache.get(root)
        if cached is not None and cached[0] == fingerprint:
            _catalog_cache.move_to_end(root)
            return cached[1]
        store = get_identity_store(root)
        catalog = (
            store.catalog() if store is not None else {"revision": 0, "people": []}
        )
        _catalog_cache[root] = (fingerprint, catalog)
        _catalog_cache.move_to_end(root)
        while len(_catalog_cache) > _CATALOG_CACHE_LIMIT:
            _catalog_cache.popitem(last=False)
        return catalog


def _file_signature(path: Path) -> tuple[int, int, int, int] | None:
    """Return a content-change fingerprint without reading file contents."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


def _member_map(catalog: dict, source: str) -> dict[str, tuple[dict, dict]]:
    members: dict[str, tuple[dict, dict]] = {}
    for person in catalog.get("people", []):
        for member in person.get("members", []):
            if member.get("source") != source:
                continue
            member_id = member.get("member_id")
            if isinstance(member_id, str):
                members[member_id] = (person, member)
    return members


def project_speaker_matches(
    raw_matches: Sequence[object],
    *,
    recordings_root: Path | str | None,
    source: str = "known_speakers",
    catalog: dict | None = None,
) -> list[ProjectedMatch]:
    """Group duplicate members, keep each person's strongest score, and filter opt-outs.

    The metadata catalog is read once for the entire batch. Members with changed
    or missing source evidence cannot inherit a merged identity.
    """
    catalog = catalog if catalog is not None else load_identity_catalog(recordings_root)
    members = _member_map(catalog, source)
    best: dict[str, ProjectedMatch] = {}
    for match in raw_matches:
        member_id = getattr(match, "member_id", None) or getattr(match, "name", None)
        if not isinstance(member_id, str) or not member_id:
            continue
        match_source = getattr(match, "source", source)
        if not isinstance(match_source, str):
            continue
        score = getattr(match, "score", None)
        if not isinstance(score, (int, float)):
            continue
        score = float(score)
        if not math.isfinite(score):
            continue
        score = min(1.0, max(-1.0, score))
        tier = str(getattr(match, "tier", "none"))
        group = members.get(member_id) if match_source == source else None
        if group is None:
            person_id = None
            name = str(getattr(match, "name", member_id))
            key = f"{match_source}:{member_id}"
        else:
            person, member = group
            if member.get("continuity_status") != "valid":
                continue
            if person.get("suggestions_enabled") is not True:
                continue
            person_id = person.get("person_id")
            name = person.get("preferred_name")
            if not isinstance(name, str) or not name:
                continue
            key = str(person_id)
        candidate = ProjectedMatch(
            name=name,
            score=score,
            tier=tier,
            person_id=person_id,
            member_id=member_id,
            source=match_source,
        )
        previous = best.get(key)
        if previous is None or candidate.score > previous.score:
            best[key] = candidate

    # Input match order is already score-descending for production libraries.
    # Stable sorting keeps source order for ties, including distinct names that
    # normalize alike; those remain separately visible to ambiguity handling.
    results = sorted(best.values(), key=lambda item: -item.score)
    return results


def project_saved_names(
    ordered_names: Sequence[tuple[str, int]],
    *,
    recordings_root: Path | str | None,
    source: str = "known_speakers",
    excluded_keys: set[str] | None = None,
    max_count: int = 200,
    catalog: dict | None = None,
) -> tuple[list[dict[str, object]], bool]:
    """Return manual choices once per enabled canonical identity."""
    catalog = catalog if catalog is not None else load_identity_catalog(recordings_root)
    members = _member_map(catalog, source)
    excluded = excluded_keys or set()
    saved: list[dict[str, object]] = []
    seen_names: set[str] = set()
    seen_people: set[str] = set()
    ambiguous = False
    for member_id, count in ordered_names:
        if not isinstance(member_id, str) or not isinstance(count, int) or count <= 0:
            continue
        group = members.get(member_id)
        if group is None:
            display = member_id
            person_id = None
            continuity = "valid"
            enabled = True
        else:
            person, member = group
            display = person.get("preferred_name")
            person_id = person.get("person_id")
            continuity = member.get("continuity_status")
            enabled = person.get("suggestions_enabled") is True
        if (
            continuity != "valid"
            or not enabled
            or not isinstance(display, str)
            or not display
        ):
            continue
        key = display.strip().casefold()
        if not key or key in excluded:
            continue
        if person_id and person_id in seen_people:
            continue
        if key in seen_names:
            ambiguous = True
            continue
        seen_names.add(key)
        if person_id:
            seen_people.add(person_id)
        if len(saved) >= max_count:
            continue
        item: dict[str, object] = {
            "name": display,
            "member_id": member_id,
            "source": source,
        }
        if person_id:
            item["person_id"] = person_id
        saved.append(item)
    return saved, ambiguous
