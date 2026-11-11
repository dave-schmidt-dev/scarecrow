"""Effective-link closure and predecessor resolution (FEAT-PRIOR-CONTEXT).

Computes the read-only transitive closure of confirmed recording connections.
Root direct decisions (confirmed, denied, removed) are read from the recording's
sidecar. Confirmed edges to earlier eligible recordings are traversed transitively.
Intermediate nodes excluded by root denials or removals are traversed without
including their content in the effective set.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scarecrow.prior_context import library
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.signature import read_cached
from scarecrow.prior_context.store import (
    CONFIRMED,
    DENIED,
    MAX_TITLE_CHARS,
    Link,
    read_links_with_status,
)
from scarecrow.prior_context.title import recording_date, recording_title
from scarecrow.session_layout import PRIOR_CONTEXT

MAX_EFFECTIVE_ROWS = 200
_PATH_HINT_CACHE_LIMIT = 512

_CACHE_LOCK = threading.Lock()
# (validated library root, recording key) -> (path, title, date, address)
_PATH_HINT_CACHE: OrderedDict[tuple[str, str], tuple[Path, str, str, str]] = (
    OrderedDict()
)


def clear_path_hint_cache() -> None:
    """Clear in-memory path and hint resolution cache."""
    with _CACHE_LOCK:
        _PATH_HINT_CACHE.clear()


def _library_root(store) -> Path:
    """Return the canonical recordings root for cache scoping."""
    return Path(getattr(store, "recordings_root", store)).resolve()


def _cache_key(store, key: str) -> tuple[str, str]:
    return str(_library_root(store)), key


def _availability_store(store):
    """Use document-store eligibility only when its validator is available."""
    return store if callable(getattr(store, "validate_address", None)) else None


def _remember_path_hint(
    cache_key: tuple[str, str], entry: tuple[Path, str, str, str]
) -> None:
    with _CACHE_LOCK:
        _PATH_HINT_CACHE[cache_key] = entry
        _PATH_HINT_CACHE.move_to_end(cache_key)
        while len(_PATH_HINT_CACHE) > _PATH_HINT_CACHE_LIMIT:
            _PATH_HINT_CACHE.popitem(last=False)


@dataclass(frozen=True)
class EffectiveLink:
    """One decision or inherited connection in the effective graph."""

    target_key: str
    state: str
    address: str = ""
    title: str = ""
    date: str = ""
    decided_at: str = ""
    score: float = 0.0
    signals: tuple[str, ...] = ()
    inherited: bool = False
    via_title: str = ""
    available: bool = True
    resolved_path: Path | None = None


@dataclass(frozen=True)
class EffectiveConnectionSet:
    """The resolved closure of direct decisions and inherited connections."""

    recording_key: str | None
    direct_confirmed: tuple[EffectiveLink, ...]
    inherited_confirmed: tuple[EffectiveLink, ...]
    direct_other: tuple[EffectiveLink, ...]
    complete: bool = True
    unavailable_keys: tuple[str, ...] = ()
    ancestor_dependency_fingerprints: tuple[tuple[str, tuple | None], ...] = ()

    @property
    def confirmed(self) -> tuple[EffectiveLink, ...]:
        """All effective confirmed links: direct first, then inherited."""
        return self.direct_confirmed + self.inherited_confirmed

    @property
    def all_links(self) -> tuple[EffectiveLink, ...]:
        """All effective links: direct confirmed, inherited confirmed, direct other."""
        return self.direct_confirmed + self.inherited_confirmed + self.direct_other

    def decided_keys(self) -> frozenset[str]:
        """All target keys decided at root or reached as confirmed predecessors."""
        keys = {link.target_key for link in self.confirmed}
        keys.update(link.target_key for link in self.direct_other)
        return frozenset(keys)


def _bounded_str(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch for ch in value if ch.isprintable())
    return cleaned[:limit]


def resolve_path_hint(
    store,
    key: str,
    hint_address: str = "",
    hint_title: str = "",
    hint_date: str = "",
    *,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Path | None, str, str, str]:
    """Resolve key to (path, title, date, address) using verified cache and hints."""
    if clock() >= deadline:
        return (
            None,
            _bounded_str(hint_title, MAX_TITLE_CHARS),
            _bounded_str(hint_date, 32),
            _bounded_str(hint_address, 255),
        )
    cache_key = _cache_key(store, key)
    root = Path(cache_key[0])
    with _CACHE_LOCK:
        cached = _PATH_HINT_CACHE.get(cache_key)
        if cached is not None:
            _PATH_HINT_CACHE.move_to_end(cache_key)
    if cached is not None:
        c_path = cached[0]
        try:
            within_root = c_path.parent.resolve() == root
        except OSError:
            within_root = False
        if (
            within_root
            and not c_path.is_symlink()
            and c_path.is_dir()
            and recording_key(c_path) == key
        ):
            sig = read_cached(c_path)
            if sig is not None and sig.recording_key == key:
                refreshed = (
                    c_path,
                    _bounded_str(sig.title, MAX_TITLE_CHARS),
                    _bounded_str(sig.date, 32),
                    _bounded_str(c_path.name, 255),
                )
                if refreshed != cached:
                    _remember_path_hint(cache_key, refreshed)
                return refreshed
            return cached
        with _CACHE_LOCK:
            _PATH_HINT_CACHE.pop(cache_key, None)

    path = library.resolve(
        store,
        key,
        hint_address=hint_address or (cached[3] if cached else ""),
        deadline=deadline,
        clock=clock,
    )
    if (
        path is None
        or path.is_symlink()
        or path.parent.resolve() != root
        or recording_key(path) != key
    ):
        return (
            None,
            _bounded_str(hint_title, MAX_TITLE_CHARS),
            _bounded_str(hint_date, 32),
            _bounded_str(hint_address, 255),
        )

    sig = read_cached(path)
    if sig is not None and sig.recording_key == key:
        title = sig.title
        day = sig.date
    elif hint_title or hint_date:
        title = hint_title
        day = hint_date
    else:
        title = recording_title(path)
        day = recording_date(path)

    entry = (
        path,
        _bounded_str(title, MAX_TITLE_CHARS),
        _bounded_str(day, 32),
        _bounded_str(path.name, 255),
    )
    _remember_path_hint(cache_key, entry)
    return entry


def _ancestor_fingerprint(path: Path) -> tuple | None:
    """Fingerprint directory identity and direct-link sidecar metadata."""
    try:
        directory = path.lstat()
        directory_identity = (directory.st_dev, directory.st_ino, directory.st_mtime_ns)
    except OSError:
        return None
    try:
        sidecar = PRIOR_CONTEXT.at(path).lstat()
        sidecar_stat = (sidecar.st_size, sidecar.st_mtime_ns, sidecar.st_ino)
    except FileNotFoundError:
        sidecar_stat = None
    except OSError as exc:
        sidecar_stat = ("unreadable", exc.errno)
    return (*directory_identity, sidecar_stat)


def check_ancestor_fingerprints_changed(
    store,
    fingerprints: tuple[tuple[str, tuple | None], ...],
) -> bool:
    """Check cached directory identities and ancestor sidecar stats."""
    for key, expected_stat in fingerprints:
        cache_key = _cache_key(store, key)
        with _CACHE_LOCK:
            cached = _PATH_HINT_CACHE.get(cache_key)
        path = cached[0] if cached is not None else None
        if path is None:
            return True
        actual_stat = _ancestor_fingerprint(path)
        if actual_stat != expected_stat:
            return True
    return False


def _extract_stamp(link: EffectiveLink) -> str:
    """Return an ISO-like sortable timestamp prefix for ordering."""
    addr = link.address
    stamp = library._timestamp(addr)
    if stamp is not None:
        return stamp
    return link.date or ""


def _sort_key(link: EffectiveLink) -> tuple[str, str]:
    return (_extract_stamp(link), link.target_key)


def _sort_newest(links: list[EffectiveLink]) -> None:
    """Sort newest first and break timestamp ties by stable key."""
    links.sort(key=lambda row: row.target_key)
    links.sort(key=_extract_stamp, reverse=True)


def resolve_effective_connections(
    store,
    session_dir: Path | str,
    *,
    deadline_s: float = library.SCAN_DEADLINE,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> EffectiveConnectionSet:
    """Compute the effective closure of direct and inherited connections."""
    session_dir = Path(session_dir)
    root_key = recording_key(session_dir)
    deadline = deadline if deadline is not None else clock() + deadline_s
    availability_store = _availability_store(store)

    status, root_link_set = read_links_with_status(session_dir)
    complete = status in ("ok", "absent")

    direct_confirmed_raw: list[Link] = []
    direct_other_raw: list[Link] = []
    root_excluded_keys: set[str] = set()

    for link in root_link_set.links:
        if link.state == CONFIRMED:
            direct_confirmed_raw.append(link)
        else:
            direct_other_raw.append(link)
            root_excluded_keys.add(link.target_key)

    direct_confirmed_links: list[EffectiveLink] = []
    direct_other_links: list[EffectiveLink] = []
    unavailable_keys: list[str] = []
    ancestor_dependency_fingerprints: list[tuple[str, tuple | None]] = []

    visited: set[str] = {root_key} if root_key else set()
    visited.update(link.target_key for link in direct_confirmed_raw)
    resolved_paths: dict[str, Path] = {root_key: session_dir} if root_key else {}
    queue: deque[tuple[str, str, Path]] = deque()

    for link in direct_confirmed_raw:
        if clock() >= deadline:
            complete = False
            direct_confirmed_links.append(
                EffectiveLink(
                    target_key=link.target_key,
                    state=CONFIRMED,
                    address=link.address,
                    title=link.title,
                    date=link.date,
                    decided_at=link.decided_at,
                    score=link.score,
                    signals=link.signals,
                    inherited=False,
                    available=False,
                )
            )
            continue
        path, title, day, addr = resolve_path_hint(
            store,
            link.target_key,
            link.address,
            link.title,
            link.date,
            deadline=deadline,
            clock=clock,
        )
        target_available = path is not None and library.is_available(
            availability_store, path
        )
        is_avail = target_available and library.is_earlier(path, session_dir)
        if not is_avail:
            complete = False
            if not target_available and (path is not None or clock() < deadline):
                unavailable_keys.append(link.target_key)
            direct_confirmed_links.append(
                EffectiveLink(
                    target_key=link.target_key,
                    state=CONFIRMED,
                    address=link.address,
                    title=link.title,
                    date=link.date,
                    decided_at=link.decided_at,
                    score=link.score,
                    signals=link.signals,
                    inherited=False,
                    available=False,
                )
            )
        else:
            visited.add(link.target_key)
            resolved_paths[link.target_key] = path
            eff_link = EffectiveLink(
                target_key=link.target_key,
                state=CONFIRMED,
                address=addr,
                title=title,
                date=day,
                decided_at=link.decided_at,
                score=link.score,
                signals=link.signals,
                inherited=False,
                available=True,
                resolved_path=path,
            )
            direct_confirmed_links.append(eff_link)
            queue.append((link.target_key, title, path))

    for link in direct_other_raw:
        if clock() >= deadline:
            complete = False
        path, title, day, addr = resolve_path_hint(
            store,
            link.target_key,
            link.address,
            link.title,
            link.date,
            deadline=deadline,
            clock=clock,
        )
        is_avail = path is not None and library.is_available(availability_store, path)
        direct_other_links.append(
            EffectiveLink(
                target_key=link.target_key,
                state=link.state,
                address=addr if path else link.address,
                title=title if path else link.title,
                date=day if path else link.date,
                decided_at=link.decided_at,
                score=link.score,
                signals=link.signals,
                inherited=False,
                available=is_avail,
                resolved_path=path,
            )
        )

    inherited_confirmed_links: list[EffectiveLink] = []

    while queue:
        total_rows = (
            len(direct_confirmed_links)
            + len(direct_other_links)
            + len(inherited_confirmed_links)
        )
        if total_rows >= MAX_EFFECTIVE_ROWS:
            complete = False
            break
        if clock() >= deadline:
            complete = False
            break

        curr_key, via_title, curr_path = queue.popleft()

        s_stat = _ancestor_fingerprint(curr_path)
        ancestor_dependency_fingerprints.append((curr_key, s_stat))

        a_status, a_linkset = read_links_with_status(curr_path)
        if a_status not in ("ok", "absent"):
            complete = False
        if a_status in ("corrupt", "unknown", "foreign", "no_identity"):
            continue

        for edge in a_linkset.confirmed():
            if edge.target_key in visited:
                prior_path = resolved_paths.get(edge.target_key)
                if prior_path is not None and not library.is_earlier(
                    prior_path, curr_path
                ):
                    complete = False
                continue
            total_rows = (
                len(direct_confirmed_links)
                + len(direct_other_links)
                + len(inherited_confirmed_links)
            )
            if total_rows >= MAX_EFFECTIVE_ROWS:
                complete = False
                break
            if clock() >= deadline:
                complete = False
                break

            t_path, t_title, t_date, t_addr = resolve_path_hint(
                store,
                edge.target_key,
                edge.address,
                edge.title,
                edge.date,
                deadline=deadline,
                clock=clock,
            )
            t_available = t_path is not None and library.is_available(
                availability_store, t_path
            )
            t_earlier = t_path is not None and library.is_earlier(t_path, curr_path)

            if not t_available or not t_earlier:
                complete = False
                # A forward edge is invalid only on this path; another older
                # target path may still legitimately reach the same recording.
                if not t_available:
                    visited.add(edge.target_key)
                if t_path is not None:
                    resolved_paths[edge.target_key] = t_path
                target_unavailable = not t_available and (
                    t_path is not None or clock() < deadline
                )
                if edge.target_key not in root_excluded_keys and target_unavailable:
                    unavailable_keys.append(edge.target_key)
                    if not (t_available and not t_earlier):
                        inherited_confirmed_links.append(
                            EffectiveLink(
                                target_key=edge.target_key,
                                state=CONFIRMED,
                                address=edge.address,
                                title=edge.title,
                                date=edge.date,
                                inherited=True,
                                via_title=via_title,
                                available=False,
                            )
                        )
                continue

            visited.add(edge.target_key)
            assert t_path is not None
            resolved_paths[edge.target_key] = t_path

            if edge.target_key not in root_excluded_keys:
                inherited_confirmed_links.append(
                    EffectiveLink(
                        target_key=edge.target_key,
                        state=CONFIRMED,
                        address=t_addr,
                        title=t_title,
                        date=t_date,
                        inherited=True,
                        via_title=via_title,
                        available=True,
                        resolved_path=t_path,
                    )
                )

            queue.append((edge.target_key, via_title, t_path))

    _sort_newest(direct_confirmed_links)
    _sort_newest(inherited_confirmed_links)
    direct_other_links.sort(
        key=lambda row: (0 if row.state == DENIED else 1, _sort_key(row))
    )

    return EffectiveConnectionSet(
        recording_key=root_key,
        direct_confirmed=tuple(direct_confirmed_links),
        inherited_confirmed=tuple(inherited_confirmed_links),
        direct_other=tuple(direct_other_links),
        complete=complete,
        unavailable_keys=tuple(dict.fromkeys(unavailable_keys)),
        ancestor_dependency_fingerprints=tuple(ancestor_dependency_fingerprints),
    )
